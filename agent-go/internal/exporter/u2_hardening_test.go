package exporter

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func u2WriteTarZstd(t *testing.T, entries ...u5Entry) (string, []byte, string) {
	t.Helper()
	raw, sha := buildTarZstd(t, entries)
	p := filepath.Join(t.TempDir(), "archive.tar.zst")
	if err := os.WriteFile(p, raw, 0o600); err != nil {
		t.Fatalf("write archive: %v", err)
	}
	return p, raw, sha
}

func u2CountDirs(t *testing.T, root string) int {
	t.Helper()
	if _, err := os.Lstat(root); errors.Is(err, os.ErrNotExist) {
		return 0
	}
	count := 0
	err := filepath.WalkDir(root, func(p string, d os.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if p != root && d.IsDir() {
			count++
		}
		return nil
	})
	if err != nil {
		t.Fatalf("walk %s: %v", root, err)
	}
	return count
}

func u2ListStagingDirs(t *testing.T, exportRoot string) []string {
	t.Helper()
	ents, err := os.ReadDir(exportRoot)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		t.Fatalf("readdir %s: %v", exportRoot, err)
	}
	var out []string
	for _, ent := range ents {
		if strings.HasPrefix(ent.Name(), ".stp-export-staging-") {
			out = append(out, ent.Name())
		}
	}
	return out
}

// U2 #1 (#4697 §4.2 U2.1): ExtractLimits.MaxDirs must bound actual unique directories
// created across both tar.TypeDir entries and nested tar.TypeReg parent paths.
func TestU2ExtractMaxDirsLimit(t *testing.T) {
	t.Run("NonPositiveMaxDirsFallsBackToDefault", func(t *testing.T) {
		if DefaultMaxExtractedDirs <= 0 {
			t.Fatalf("DefaultMaxExtractedDirs must be positive, got %d", DefaultMaxExtractedDirs)
		}
		for _, v := range []int{0, -1, -100} {
			got := (ExtractLimits{MaxDirs: v}).withDefaults().MaxDirs
			if got != DefaultMaxExtractedDirs {
				t.Fatalf("MaxDirs=%d resolved to %d, want %d", v, got, DefaultMaxExtractedDirs)
			}
		}
	})

	t.Run("EmptyDirsExceedMaxDirs", func(t *testing.T) {
		arcPath, _, _ := u2WriteTarZstd(t,
			u5Entry{Name: "d1", Typeflag: tar.TypeDir},
			u5Entry{Name: "d2", Typeflag: tar.TypeDir},
			u5Entry{Name: "d3", Typeflag: tar.TypeDir},
			u5Entry{Name: "d4", Typeflag: tar.TypeDir},
			u5Entry{Name: "d5", Typeflag: tar.TypeDir},
			u5Entry{Name: "ok.txt", Body: []byte("ok")},
		)
		dst := filepath.Join(t.TempDir(), "out_empty_dirs")
		_, err := ExtractTarZstdSafe(context.Background(), arcPath, dst, ExtractLimits{MaxDirs: 3})
		if !errors.Is(err, ErrArchiveLimitExceeded) {
			t.Fatalf("expected ErrArchiveLimitExceeded for empty dirs > MaxDirs, got: %v", err)
		}
		if n := u2CountDirs(t, dst); n > 3 {
			t.Fatalf("expected at most 3 directories created before stopping, got %d", n)
		}
	})

	t.Run("DeepRegFileParentsExceedMaxDirs", func(t *testing.T) {
		arcPath, _, _ := u2WriteTarZstd(t,
			u5Entry{Name: "a/b/c/d/e/file.txt", Body: []byte("deep")},
		)
		dst := filepath.Join(t.TempDir(), "out_deep_reg")
		_, err := ExtractTarZstdSafe(context.Background(), arcPath, dst, ExtractLimits{MaxDirs: 3})
		if !errors.Is(err, ErrArchiveLimitExceeded) {
			t.Fatalf("expected ErrArchiveLimitExceeded for nested TypeReg parents > MaxDirs, got: %v", err)
		}
		if n := u2CountDirs(t, dst); n > 3 {
			t.Fatalf("expected at most 3 directories created before stopping, got %d", n)
		}
	})

	t.Run("SharedDirsCountedOnce", func(t *testing.T) {
		arcPath, _, _ := u2WriteTarZstd(t,
			u5Entry{Name: "a", Typeflag: tar.TypeDir},
			u5Entry{Name: "a/b/f1.txt", Body: []byte("1")},
			u5Entry{Name: "a/b/f2.txt", Body: []byte("2")},
			u5Entry{Name: "a/c/f3.txt", Body: []byte("3")},
		)
		dst := filepath.Join(t.TempDir(), "out_shared_dirs")
		files, err := ExtractTarZstdSafe(context.Background(), arcPath, dst, ExtractLimits{MaxDirs: 3})
		if err != nil {
			t.Fatalf("expected 3 unique dirs to fit MaxDirs=3, got: %v", err)
		}
		if files != 3 {
			t.Fatalf("expected 3 extracted files, got %d", files)
		}
		if n := u2CountDirs(t, dst); n != 3 {
			t.Fatalf("expected exactly 3 unique dirs on disk, got %d", n)
		}
	})
}

// U2 #2 (#4697 §4.2 U2.2): create_new stages inside ExportRoot, validates paths in staging
// against final vendorPath, promotes atomically with RENAME_NOREPLACE (never overwriting an
// existing empty targetDir), cleans staging on failure, and preserves idempotent resume.
func TestU2CreateNewStagingPromotionAndConflict(t *testing.T) {
	mtkTar, mtkSHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "ZZ_INTERNAL", Body: []byte("JE,1,2")},
		{Name: "db.01.JE.dbg", Body: []byte("dbg-bytes")},
	})
	uniTar, uniSHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "unievent_info", Body: []byte("ANR com.demo.u2")},
	})

	newDualClaim := func(s3URL, targetFolder string) ClaimResponse {
		return ClaimResponse{
			PackageID:        "dlv_u2_stage",
			RootPlanRunID:    6001,
			ManifestSHA256:   strings.Repeat("a", 64),
			TargetFolderName: targetFolder,
			MergeStrategy:    "create_new",
			VendorPathPrefix: "/home/jxtinno",
			Slices: []ClaimSlice{
				{
					SliceKey:     "mtk__V150_11111111",
					Platform:     "mtk",
					BuildVersion: "MLD-V150",
					BuildSlug:    "V150_11111111",
					SliceDirName: "mtk_V150_11111111",
					IssueCount:   1,
					Representatives: []ClaimRepresentative{{
						IssueIndex: 1, OccurrenceKey: "occ-u2-mtk", Serial: "SER1", Entry: "db.01.JE",
						ObjectKey: "runs/6001/mtk.tar.zst", SHA256: mtkSHA, SizeBytes: int64(len(mtkTar)),
						PresignedGetURL: s3URL + "/mtk.tar.zst",
					}},
				},
				{
					SliceKey:     "unisoc__V56_22222222",
					Platform:     "unisoc",
					BuildVersion: "P532-V56",
					BuildSlug:    "V56_22222222",
					SliceDirName: "unisoc_V56_22222222",
					IssueCount:   1,
					Representatives: []ClaimRepresentative{{
						IssueIndex: 1, OccurrenceKey: "occ-u2-uni", Serial: "SER2", Entry: "ANR.6001",
						ObjectKey: "runs/6001/uni.tar.zst", SHA256: uniSHA, SizeBytes: int64(len(uniTar)),
						PresignedGetURL: s3URL + "/uni.tar.zst",
					}},
				},
			},
		}
	}

	newS3 := func(t *testing.T) *httptest.Server {
		t.Helper()
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/mtk.tar.zst":
				_, _ = w.Write(mtkTar)
			case "/uni.tar.zst":
				_, _ = w.Write(uniTar)
			default:
				http.NotFound(w, r)
			}
		}))
		t.Cleanup(srv.Close)
		return srv
	}

	t.Run("MidwayFailureLeavesNoTargetOrStagingAndRetrySucceeds", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		s3Srv := newS3(t)
		claim := newDualClaim(s3Srv.URL, "U2_Retry_Target")
		_, cpSrv := newU5FakeCP(t, claim)

		var failOnce atomic.Bool
		failOnce.Store(true)
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			DecLockDir: filepath.Join(t.TempDir(), "locks"),
			DecExtractHook: func(_ context.Context, dbgPath, workDir string) (string, error) {
				if failOnce.CompareAndSwap(true, false) {
					return "", fmt.Errorf("%w: injected crash mid-export", ErrDecMissing)
				}
				decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
				if err := os.MkdirAll(decDir, 0o755); err != nil {
					return "", err
				}
				if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("recovered ok"), 0o644); err != nil {
					return "", err
				}
				return decDir, nil
			},
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatal(err)
		}

		if _, err := runner.Execute(context.Background(), "exp_u2_crash"); !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected injected ErrDecMissing, got: %v", err)
		}
		targetDir := filepath.Join(exportRoot, "U2_Retry_Target")
		if _, err := os.Lstat(targetDir); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("targetDir must not exist after mid-way failure, lstat err=%v", err)
		}
		if leftovers := u2ListStagingDirs(t, exportRoot); len(leftovers) != 0 {
			t.Fatalf("expected staging dir cleaned up after failure, leftovers=%v", leftovers)
		}

		// Retry same export_id must succeed cleanly.
		res, err := runner.Execute(context.Background(), "exp_u2_crash")
		if err != nil {
			t.Fatalf("retry of same export_id failed: %v", err)
		}
		if res.Receipt == nil || res.Receipt.Schema != ExportReceiptSchema || res.Receipt.SchemaVersion != ExportReceiptSchemaVersion {
			t.Fatalf("unexpected receipt schema: %+v", res.Receipt)
		}
		if leftovers := u2ListStagingDirs(t, exportRoot); len(leftovers) != 0 {
			t.Fatalf("expected no staging leftovers after success, leftovers=%v", leftovers)
		}
	})

	t.Run("Phase3StagingVerificationAndPostPromotionPathsMatch", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		s3Srv := newS3(t)
		claim := newDualClaim(s3Srv.URL, "U2_Stage_OK")
		cp, cpSrv := newU5FakeCP(t, claim)
		targetDir := filepath.Join(exportRoot, "U2_Stage_OK")

		var sawTargetAbsentInPhase3 atomic.Bool
		var sawStagingPresentInPhase3 atomic.Bool
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			DecLockDir: filepath.Join(t.TempDir(), "locks"),
			DecExtractHook: func(_ context.Context, dbgPath, workDir string) (string, error) {
				if _, err := os.Lstat(targetDir); errors.Is(err, os.ErrNotExist) {
					sawTargetAbsentInPhase3.Store(true)
				}
				if len(u2ListStagingDirs(t, exportRoot)) == 1 {
					sawStagingPresentInPhase3.Store(true)
				}
				decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
				if err := os.MkdirAll(decDir, 0o755); err != nil {
					return "", err
				}
				if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("ok"), 0o644); err != nil {
					return "", err
				}
				return decDir, nil
			},
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatal(err)
		}

		res, err := runner.Execute(context.Background(), "exp_u2_stage_ok")
		if err != nil {
			t.Fatalf("Execute failed: %v", err)
		}
		if !sawTargetAbsentInPhase3.Load() {
			t.Fatalf("targetDir must NOT exist yet during Phase 3 staging")
		}
		if !sawStagingPresentInPhase3.Load() {
			t.Fatalf("expected hidden .stp-export-staging-* dir under ExportRoot during Phase 3")
		}
		if leftovers := u2ListStagingDirs(t, exportRoot); len(leftovers) != 0 {
			t.Fatalf("expected no staging leftovers after promotion, leftovers=%v", leftovers)
		}

		// Verify rendered vendorPaths reference final targetFolder and resolve on disk.
		gotPaths := cp.rendered()
		if len(gotPaths) != 2 {
			t.Fatalf("expected 2 rendered vendor paths, got %v", gotPaths)
		}
		wantMTK := "/home/jxtinno/U2_Stage_OK/mtk_V150_11111111/SER1/aee_exp/db.01.JE/db.01.JE.dbg.DEC/__exp_main.txt"
		wantUNI := "/home/jxtinno/U2_Stage_OK/unisoc_V56_22222222/SER2/ANR.6001/"
		if gotPaths[0] != wantMTK || gotPaths[1] != wantUNI {
			t.Fatalf("rendered vendor paths mismatch: got=%v want=[%s %s]", gotPaths, wantMTK, wantUNI)
		}
		for _, vp := range gotPaths {
			local, err := mapVendorPathToLocal(strings.TrimRight(vp, "/"), exportRoot, "/home/jxtinno")
			if err != nil {
				t.Fatalf("mapVendorPathToLocal(%q): %v", vp, err)
			}
			if _, err := os.Lstat(local); err != nil {
				t.Fatalf("expected promoted local path %s to exist: %v", local, err)
			}
		}

		// Check top-level receipt schema + disk file + promoted directory permissions.
		topReceipt := filepath.Join(targetDir, "export_receipt_exp_u2_stage_ok.json")
		if _, err := os.Lstat(topReceipt); err != nil {
			t.Fatalf("missing top-level receipt: %v", err)
		}
		fi, err := os.Lstat(targetDir)
		if err != nil || fi.Mode().Perm() != 0o755 {
			t.Fatalf("expected promoted targetDir mode 0755, got fi=%v err=%v", fi, err)
		}
		if res.Receipt.MergeStrategy != "create_new" || res.Receipt.TargetFolderName != "U2_Stage_OK" {
			t.Fatalf("unexpected receipt metadata: %+v", res.Receipt)
		}
	})

	t.Run("ConcurrentEmptyTargetDirReturnsErrTargetConflict", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		s3Srv := newS3(t)
		claim := newDualClaim(s3Srv.URL, "U2_Race_Empty")
		targetDir := filepath.Join(exportRoot, "U2_Race_Empty")

		var mu sync.Mutex
		var completeCalls []CompleteRequest
		cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			defer mu.Unlock()
			switch {
			case strings.HasSuffix(r.URL.Path, "/claim"):
				resp := claim
				resp.ExportID = "exp_u2_race"
				resp.Attempt = 1
				_ = json.NewEncoder(w).Encode(map[string]any{"data": resp, "error": nil})
			case strings.HasSuffix(r.URL.Path, "/render-final-xls"):
				// Simulate a concurrent process creating an EMPTY targetDir right before promotion.
				if err := os.Mkdir(targetDir, 0o755); err != nil {
					http.Error(w, err.Error(), http.StatusInternalServerError)
					return
				}
				var req RenderFinalXlsRequest
				_ = json.NewDecoder(r.Body).Decode(&req)
				var outSlices []RenderedFinalXlsSlice
				for _, sl := range req.Slices {
					xlsBytes := []byte("XLS:" + sl.SliceKey)
					sum := sha256.Sum256(xlsBytes)
					prefix := "Result_None_None_MonkeyAEE_SH_"
					if strings.HasPrefix(sl.SliceKey, "unisoc__") {
						prefix = "Result_None_None_MonkeyAEE_SPRD_"
					}
					outSlices = append(outSlices, RenderedFinalXlsSlice{
						SliceKey:     sl.SliceKey,
						SliceDirName: strings.Replace(sl.SliceKey, "__", "_", 1),
						Filename:     prefix + "20261228_120000.xls",
						SHA256:       hex.EncodeToString(sum[:]),
						SizeBytes:    int64(len(xlsBytes)),
						ContentB64:   base64.StdEncoding.EncodeToString(xlsBytes),
					})
				}
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data": RenderFinalXlsResponse{
						ExportID:       "exp_u2_race",
						PackageID:      claim.PackageID,
						ManifestSHA256: claim.ManifestSHA256,
						Attempt:        req.Attempt,
						TSCompact:      "20261228_120000",
						Slices:         outSlices,
					},
					"error": nil,
				})
			case strings.HasSuffix(r.URL.Path, "/complete"):
				var req CompleteRequest
				_ = json.NewDecoder(r.Body).Decode(&req)
				completeCalls = append(completeCalls, req)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data":  ExportStatusOut{ExportID: "exp_u2_race", Status: req.Status, Attempt: req.Attempt},
					"error": nil,
				})
			}
		}))
		defer cpSrv.Close()

		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			DecLockDir: filepath.Join(t.TempDir(), "locks"),
			DecExtractHook: func(_ context.Context, dbgPath, workDir string) (string, error) {
				decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
				if err := os.MkdirAll(decDir, 0o755); err != nil {
					return "", err
				}
				if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("ok"), 0o644); err != nil {
					return "", err
				}
				return decDir, nil
			},
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatal(err)
		}

		if _, err := runner.Execute(context.Background(), "exp_u2_race"); !errors.Is(err, ErrTargetConflict) {
			t.Fatalf("expected ErrTargetConflict when empty targetDir appears before promotion, got: %v", err)
		}
		if leftovers := u2ListStagingDirs(t, exportRoot); len(leftovers) != 0 {
			t.Fatalf("expected staging dir cleaned up after promotion conflict, leftovers=%v", leftovers)
		}
		ents, err := os.ReadDir(targetDir)
		if err != nil {
			t.Fatalf("pre-existing empty targetDir should still exist: %v", err)
		}
		if len(ents) != 0 {
			t.Fatalf("pre-existing empty targetDir must NOT be overwritten, got entries: %v", ents)
		}
		mu.Lock()
		defer mu.Unlock()
		if len(completeCalls) != 1 || completeCalls[0].ErrorCode != "delivery_target_conflict" {
			t.Fatalf("expected FAILED/delivery_target_conflict reported, got %+v", completeCalls)
		}
	})

	t.Run("PromoteDirNoReplacePrimaryAndFallbackPaths", func(t *testing.T) {
		tmp := t.TempDir()
		src := filepath.Join(tmp, "src")
		dst := filepath.Join(tmp, "dst")
		_ = os.MkdirAll(src, 0o755)
		_ = os.WriteFile(filepath.Join(src, "marker"), []byte("from-src"), 0o644)
		_ = os.MkdirAll(dst, 0o755)

		// Primary path error mapping: EEXIST and ENOTEMPTY -> ErrTargetConflict.
		for _, errno := range []syscall.Errno{syscall.EEXIST, syscall.ENOTEMPTY} {
			err := promoteDirNoReplaceWith(src, dst, func(_, _ string) error { return errno })
			if !errors.Is(err, ErrTargetConflict) {
				t.Fatalf("errno %v: expected ErrTargetConflict, got %v", errno, err)
			}
		}

		// Fallback path (ENOSYS / EINVAL) against existing EMPTY targetDir -> ErrTargetConflict.
		for _, errno := range []syscall.Errno{syscall.ENOSYS, syscall.EINVAL} {
			err := promoteDirNoReplaceWith(src, dst, func(_, _ string) error { return errno })
			if !errors.Is(err, ErrTargetConflict) {
				t.Fatalf("fallback %v on empty dst: expected ErrTargetConflict, got %v", errno, err)
			}
			ents, rerr := os.ReadDir(dst)
			if rerr != nil || len(ents) != 0 {
				t.Fatalf("fallback %v must not overwrite empty dst: ents=%v err=%v", errno, ents, rerr)
			}
		}

		// Fallback path (ENOSYS) against absent targetDir -> renames cleanly.
		absent := filepath.Join(tmp, "absent")
		if err := promoteDirNoReplaceWith(src, absent, func(_, _ string) error { return syscall.ENOSYS }); err != nil {
			t.Fatalf("fallback ENOSYS on absent dst failed: %v", err)
		}
		got, err := os.ReadFile(filepath.Join(absent, "marker"))
		if err != nil || string(got) != "from-src" {
			t.Fatalf("unexpected marker after fallback rename: %q err=%v", string(got), err)
		}
	})
}

// U2 #3 (#4697 §4.2 U2.3): bounded aee_extract output (1 MiB cap), multi-.dbg fallback
// on single-file corruption, aggregated error when all fail, and immediate ctx cancel stop.
func TestU2MultiDbgFallbackCancelAndBoundedOutput(t *testing.T) {
	writeTool := func(name, body string) string {
		p := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(p, []byte("#!/bin/sh\n"+body+"\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		return p
	}

	t.Run("CappedBufferBoundsTo1MiB", func(t *testing.T) {
		cb := newCappedBuffer(DefaultMaxAEEExtractOutputBytes)
		chunk := bytes.Repeat([]byte("X"), 1024*1024)
		for i := 0; i < 5; i++ {
			n, err := cb.Write(chunk)
			if err != nil || n != len(chunk) {
				t.Fatalf("Write(%d): n=%d err=%v", i, n, err)
			}
		}
		if !cb.Truncated() {
			t.Fatalf("expected Truncated() == true after 5 MiB")
		}
		if len(cb.String()) != DefaultMaxAEEExtractOutputBytes {
			t.Fatalf("expected capped length %d, got %d", DefaultMaxAEEExtractOutputBytes, len(cb.String()))
		}
	})

	t.Run("Noisy5MiBOutputDoesNotOOM", func(t *testing.T) {
		tool := writeTool("aee_noisy_fail", `
dd if=/dev/zero bs=1048576 count=5 2>/dev/null | tr '\0' 'N'
exit 255
`)
		entry := filepath.Join(t.TempDir(), "db.01.JE")
		_ = os.MkdirAll(entry, 0o755)
		_ = os.WriteFile(filepath.Join(entry, "a.dbg"), []byte("noise"), 0o644)
		_, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing, got: %v", err)
		}
		if len(err.Error()) > DefaultMaxAEEExtractOutputBytes+4096 {
			t.Fatalf("error output was not bounded: len=%d", len(err.Error()))
		}
	})

	t.Run("FirstCorruptDbgFallsBackToSecond", func(t *testing.T) {
		entry := filepath.Join(t.TempDir(), "db.02.JE")
		_ = os.MkdirAll(entry, 0o755)
		_ = os.WriteFile(filepath.Join(entry, "a.dbg"), []byte("corrupt"), 0o644)
		_ = os.WriteFile(filepath.Join(entry, "b.dbg"), []byte("good"), 0o644)

		var calls []string
		dec, expMain, extracted, err := EnsureMTKDecExtracted(
			context.Background(),
			entry,
			"",
			filepath.Join(t.TempDir(), "locks"),
			func(_ context.Context, dbgPath, workDir string) (string, error) {
				base := filepath.Base(dbgPath)
				calls = append(calls, base)
				if base == "a.dbg" {
					return "", fmt.Errorf("%w: corrupt dbg", ErrDecMissing)
				}
				decDir := filepath.Join(workDir, base+".DEC")
				if err := os.MkdirAll(decDir, 0o755); err != nil {
					return "", err
				}
				if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("Exception Class: Java\n"), 0o644); err != nil {
					return "", err
				}
				return decDir, nil
			},
		)
		if err != nil || !extracted || dec != "b.dbg.DEC" || !strings.HasSuffix(expMain, "__exp_main.txt") {
			t.Fatalf("expected fallback to b.dbg.DEC, got dec=%q exp=%q extracted=%v err=%v", dec, expMain, extracted, err)
		}
		if len(calls) != 2 || calls[0] != "a.dbg" || calls[1] != "b.dbg" {
			t.Fatalf("expected [a.dbg b.dbg], got %v", calls)
		}
	})

	t.Run("AllCorruptDbgAggregatesErrors", func(t *testing.T) {
		entry := filepath.Join(t.TempDir(), "db.03.JE")
		_ = os.MkdirAll(entry, 0o755)
		_ = os.WriteFile(filepath.Join(entry, "a.dbg"), []byte("bad1"), 0o644)
		_ = os.WriteFile(filepath.Join(entry, "b.dbg"), []byte("bad2"), 0o644)

		_, _, _, err := EnsureMTKDecExtracted(
			context.Background(),
			entry,
			"",
			filepath.Join(t.TempDir(), "locks"),
			func(_ context.Context, dbgPath, _ string) (string, error) {
				return "", fmt.Errorf("%w: bad %s", ErrDecMissing, filepath.Base(dbgPath))
			},
		)
		if !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing, got: %v", err)
		}
		msg := err.Error()
		if !strings.Contains(msg, "a.dbg") || !strings.Contains(msg, "b.dbg") {
			t.Fatalf("expected aggregated error mentioning both a.dbg and b.dbg, got: %s", msg)
		}
	})

	t.Run("CanceledCtxStopsImmediately", func(t *testing.T) {
		entry := filepath.Join(t.TempDir(), "db.04.JE")
		_ = os.MkdirAll(entry, 0o755)
		_ = os.WriteFile(filepath.Join(entry, "a.dbg"), []byte("1"), 0o644)
		_ = os.WriteFile(filepath.Join(entry, "b.dbg"), []byte("2"), 0o644)

		// Pre-canceled ctx before loop starts.
		preCtx, preCancel := context.WithCancel(context.Background())
		preCancel()
		var preCalls atomic.Int32
		_, _, _, err := EnsureMTKDecExtracted(
			preCtx,
			entry,
			"",
			filepath.Join(t.TempDir(), "locks"),
			func(_ context.Context, _, _ string) (string, error) {
				preCalls.Add(1)
				return "", errors.New("should not run")
			},
		)
		if !errors.Is(err, context.Canceled) || preCalls.Load() != 0 {
			t.Fatalf("expected immediate context.Canceled with 0 calls, got calls=%d err=%v", preCalls.Load(), err)
		}

		// Canceled mid-loop inside first .dbg hook (even if hook returns a non-context error).
		midCtx, midCancel := context.WithCancel(context.Background())
		var midCalls []string
		_, _, _, err = EnsureMTKDecExtracted(
			midCtx,
			entry,
			"",
			filepath.Join(t.TempDir(), "locks2"),
			func(_ context.Context, dbgPath, _ string) (string, error) {
				midCalls = append(midCalls, filepath.Base(dbgPath))
				midCancel()
				return "", fmt.Errorf("%w: interrupted corrupt dbg", ErrDecMissing)
			},
		)
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("expected context.Canceled on mid-loop cancel, got: %v", err)
		}
		if len(midCalls) != 1 || midCalls[0] != "a.dbg" {
			t.Fatalf("expected loop to stop after a.dbg on cancel, got calls=%v", midCalls)
		}
	})
}

// U2 #4 (#4697 §4.2 U2.4 / B-5): NewControlPlaneClient and NewLoopbackHTTPClient must
// refuse HTTP redirects so X-STP-Exporter-Token never leaks and loopback bypass is blocked.
func TestU2HTTPClientsRefuseRedirects(t *testing.T) {
	var evilHits atomic.Int64
	var leakedToken atomic.Value
	evilSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		evilHits.Add(1)
		leakedToken.Store(r.Header.Get("X-STP-Exporter-Token"))
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"data":{},"error":null}`))
	}))
	defer evilSrv.Close()

	redirectSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, evilSrv.URL+"/stolen", http.StatusFound)
	}))
	defer redirectSrv.Close()

	t.Run("ControlPlaneClientDefaultRefuses302NoTokenLeak", func(t *testing.T) {
		cp := NewControlPlaneClient(redirectSrv.URL, "super-secret-exporter-token", nil)
		_, err := cp.ClaimExport(context.Background(), "exp_redirect", "storage-831")
		if err == nil {
			t.Fatalf("expected error on 302 redirect")
		}
		var apiErr *ControlPlaneAPIError
		if !errors.As(err, &apiErr) || apiErr.StatusCode != http.StatusFound {
			t.Fatalf("expected ControlPlaneAPIError 302, got: %v", err)
		}
		if evilHits.Load() != 0 {
			t.Fatalf("evil redirect target was hit %d times (token=%v)", evilHits.Load(), leakedToken.Load())
		}
	})

	t.Run("ControlPlaneClientCallerClientWithoutCheckRedirectProtected", func(t *testing.T) {
		callerClient := redirectSrv.Client()
		if callerClient.CheckRedirect != nil {
			t.Fatalf("expected test server client CheckRedirect to start nil")
		}
		cp := NewControlPlaneClient(redirectSrv.URL, "super-secret-exporter-token", callerClient)
		_, err := cp.ClaimExport(context.Background(), "exp_redirect2", "storage-831")
		if err == nil {
			t.Fatalf("expected error on 302 redirect with caller client")
		}
		if callerClient.CheckRedirect != nil {
			t.Fatalf("NewControlPlaneClient must not mutate caller http.Client")
		}
		if evilHits.Load() != 0 {
			t.Fatalf("evil redirect target was hit %d times (token=%v)", evilHits.Load(), leakedToken.Load())
		}
	})

	t.Run("LoopbackHTTPClientRefuses302", func(t *testing.T) {
		client := NewLoopbackHTTPClient("", 5*time.Second)
		dst := filepath.Join(t.TempDir(), "arc.tar.zst")
		err := DownloadAndVerifyArchive(
			context.Background(),
			client,
			redirectSrv.URL+"/archive.tar.zst",
			dst,
			strings.Repeat("a", 64),
			10,
			1024,
		)
		if err == nil || !strings.Contains(err.Error(), "HTTP 302") {
			t.Fatalf("expected HTTP 302 refusal from NewLoopbackHTTPClient, got: %v", err)
		}
		if evilHits.Load() != 0 {
			t.Fatalf("evil redirect target was hit %d times via loopback client", evilHits.Load())
		}
	})
}
