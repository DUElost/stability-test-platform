package pkgcache

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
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

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
)

type tarSpec struct {
	name     string
	typeflag byte
	body     string
	linkname string
	mode     int64
}

func buildTarGzBytes(t *testing.T, entries []tarSpec) ([]byte, string) {
	t.Helper()
	var buf bytes.Buffer
	gzw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gzw)
	for _, e := range entries {
		mode := e.mode
		if mode == 0 {
			if e.typeflag == tar.TypeDir {
				mode = 0o755
			} else {
				mode = 0o644
			}
		}
		var hdr *tar.Header
		if e.typeflag == tar.TypeXGlobalHeader {
			hdr = &tar.Header{
				Typeflag:   tar.TypeXGlobalHeader,
				PAXRecords: map[string]string{"comment": "git-archive-meta"},
			}
		} else {
			hdr = &tar.Header{
				Name:     e.name,
				Typeflag: e.typeflag,
				Mode:     mode,
				Size:     int64(len(e.body)),
				Linkname: e.linkname,
			}
			if e.typeflag != tar.TypeReg {
				hdr.Size = 0
			}
		}
		if err := tw.WriteHeader(hdr); err != nil {
			t.Fatalf("WriteHeader(%s): %v", e.name, err)
		}
		if e.typeflag == tar.TypeReg {
			if _, err := tw.Write([]byte(e.body)); err != nil {
				t.Fatalf("Write(%s): %v", e.name, err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatalf("tar Close: %v", err)
	}
	if err := gzw.Close(); err != nil {
		t.Fatalf("gzip Close: %v", err)
	}
	raw := buf.Bytes()
	sum := sha256.Sum256(raw)
	return raw, hex.EncodeToString(sum[:])
}

type fakeDownloader struct {
	objects map[string][]byte
	calls   atomic.Int32
}

func (f *fakeDownloader) DownloadFile(
	_ context.Context,
	role objstore.ObjectRole,
	objectKey string,
	destPath string,
	expectedSHA256 string,
) (objstore.TransferResult, error) {
	f.calls.Add(1)
	if role != objstore.RoleTool {
		return objstore.TransferResult{}, errors.New("expected RoleTool")
	}
	raw, ok := f.objects[objectKey]
	if !ok {
		return objstore.TransferResult{}, errors.New("object not found")
	}
	sum := sha256.Sum256(raw)
	got := hex.EncodeToString(sum[:])
	if expectedSHA256 != "" && got != expectedSHA256 {
		return objstore.TransferResult{SHA256Hex: got}, objstore.ErrChecksumMismatch
	}
	if err := os.WriteFile(destPath, raw, 0o600); err != nil {
		return objstore.TransferResult{}, err
	}
	return objstore.TransferResult{Bytes: int64(len(raw)), SHA256Hex: got}, nil
}

func TestSyncPackagesCacheHitAndADR0051MarkerScanParity(t *testing.T) {
	tarBytes, pkgSHA := buildTarGzBytes(t, []tarSpec{
		{name: "run.py", typeflag: tar.TypeReg, body: "print('hello v2')\n", mode: 0o755},
		{name: "lib/helper.py", typeflag: tar.TypeReg, body: "X = 1\n"},
	})
	dl := &fakeDownloader{
		objects: map[string][]byte{
			"tools/packages/monkey_launch/2.3.11.tar.gz": tarBytes,
		},
	}
	root := t.TempDir()
	cache, err := NewCache(root, dl)
	if err != nil {
		t.Fatalf("NewCache: %v", err)
	}

	// 1. First sync downloads, verifies SHA-256, extracts, and writes .stp-verified.
	sum1 := cache.SyncPackages(context.Background(), []natsclient.SyncPackagesItem{
		{Name: "monkey_launch", Version: "2.3.11", ExpectedSHA256: pkgSHA},
	})
	if sum1.Failed != 0 || !sum1.Changed || sum1.Results[0].Status != "installed" {
		t.Fatalf("unexpected first sync summary: %+v", sum1)
	}
	if dl.calls.Load() != 1 {
		t.Fatalf("expected 1 download call, got %d", dl.calls.Load())
	}

	// 2. ScanInstalled MUST emit the exact ADR-0051 tarball package_sha256 from .stp-verified!
	pkgs := ScanInstalled(root)
	if len(pkgs) != 1 || pkgs[0].GetName() != "monkey_launch" || pkgs[0].GetVersion() != "2.3.11" || pkgs[0].GetSha256() != pkgSHA {
		t.Fatalf("ScanInstalled mismatch: got %+v want sha=%s", pkgs, pkgSHA)
	}

	// 3. Second sync with identical expected_sha256 MUST hit cache (0 extra downloads).
	sum2 := cache.SyncPackages(context.Background(), []natsclient.SyncPackagesItem{
		{Name: "monkey_launch", Version: "2.3.11", ExpectedSHA256: pkgSHA},
	})
	if sum2.Failed != 0 || sum2.Changed || sum2.Results[0].Status != "cached" {
		t.Fatalf("expected cache hit on second sync, got %+v", sum2)
	}
	if dl.calls.Load() != 1 {
		t.Fatalf("cache hit should not re-download, got calls=%d", dl.calls.Load())
	}

	// 4. Checksum mismatch must fail closed and leave existing good package intact.
	wrongSHA := "0000000000000000000000000000000000000000000000000000000000000000"
	sumBad := cache.SyncPackages(context.Background(), []natsclient.SyncPackagesItem{
		{Name: "monkey_launch", Version: "2.3.11", ExpectedSHA256: wrongSHA},
	})
	if sumBad.Failed != 1 || !errors.Is(sumBad.Results[0].Error, objstore.ErrChecksumMismatch) {
		t.Fatalf("expected ErrChecksumMismatch, got %+v", sumBad)
	}
	if pkgsAfter := ScanInstalled(root); len(pkgsAfter) != 1 || pkgsAfter[0].GetSha256() != pkgSHA {
		t.Fatalf("failed sync corrupted existing verified package: %+v", pkgsAfter)
	}
}

func TestExtractTarGzSafeRejectsUnsafe3169Vectors(t *testing.T) {
	cases := []struct {
		name    string
		entries []tarSpec
	}{
		{
			name: "parent_traversal",
			entries: []tarSpec{
				{name: "../escape.py", typeflag: tar.TypeReg, body: "evil"},
			},
		},
		{
			name: "absolute_path",
			entries: []tarSpec{
				{name: "/etc/evil", typeflag: tar.TypeReg, body: "evil"},
			},
		},
		{
			name: "hardlink_rejected",
			entries: []tarSpec{
				{name: "a.py", typeflag: tar.TypeReg, body: "ok"},
				{name: "b.py", typeflag: tar.TypeLink, linkname: "a.py"},
			},
		},
		{
			name: "duplicate_member_rejected",
			entries: []tarSpec{
				{name: "run.py", typeflag: tar.TypeReg, body: "v1"},
				{name: "run.py", typeflag: tar.TypeReg, body: "v2"},
			},
		},
		{
			name: "relative_symlink_escape_rejected",
			entries: []tarSpec{
				{name: "badlink", typeflag: tar.TypeSymlink, linkname: "../../etc/passwd"},
			},
		},
		{
			name: "disallowed_absolute_symlink_rejected",
			entries: []tarSpec{
				{name: "badabs", typeflag: tar.TypeSymlink, linkname: "/etc/passwd"},
			},
		},
		{
			name: "write_through_relative_symlink_prefix_3169_rejected",
			entries: []tarSpec{
				{name: "d", typeflag: tar.TypeSymlink, linkname: "realdir"},
				{name: "d/payload.py", typeflag: tar.TypeReg, body: "escape"},
			},
		},
		{
			name: "write_through_allowed_venv_symlink_prefix_3169_rejected",
			entries: []tarSpec{
				{name: "venv/bin/python3", typeflag: tar.TypeSymlink, linkname: "/usr/bin/python3"},
				{name: "venv/bin/python3/payload.py", typeflag: tar.TypeReg, body: "escape"},
			},
		},
		{
			name: "forged_verify_marker_rejected",
			entries: []tarSpec{
				{name: ".stp-verified", typeflag: tar.TypeReg, body: "forged"},
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw, _ := buildTarGzBytes(t, tc.entries)
			tarPath := filepath.Join(t.TempDir(), "bad.tar.gz")
			if err := os.WriteFile(tarPath, raw, 0o600); err != nil {
				t.Fatalf("WriteFile: %v", err)
			}
			dest := t.TempDir()
			err := ExtractTarGzSafe(tarPath, dest)
			if !errors.Is(err, ErrUnsafeArchive) {
				t.Fatalf("case %s: expected ErrUnsafeArchive, got %v", tc.name, err)
			}
		})
	}

	// Positive sanity: allowlisted system python symlink + in-root relative symlink + PAX global header (git archive).
	rawOK, _ := buildTarGzBytes(t, []tarSpec{
		{name: "pax_global_header", typeflag: tar.TypeXGlobalHeader},
		{name: "venv/bin/python3", typeflag: tar.TypeSymlink, linkname: "/usr/bin/python3"},
		{name: "venv/bin/python", typeflag: tar.TypeSymlink, linkname: "python3"},
		{name: "run.py", typeflag: tar.TypeReg, body: "print('ok')\n"},
	})
	tarOK := filepath.Join(t.TempDir(), "ok.tar.gz")
	if err := os.WriteFile(tarOK, rawOK, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	if err := ExtractTarGzSafe(tarOK, t.TempDir()); err != nil {
		t.Fatalf("expected valid venv symlink package to extract cleanly, got %v", err)
	}
}

func TestPkgCacheWithRealObjstoreClientEnforcingRoleToolPrefix(t *testing.T) {
	tarBytes, pkgSHA := buildTarGzBytes(t, []tarSpec{
		{name: "run.py", typeflag: tar.TypeReg, body: "print('r1-verified')\n", mode: 0o755},
	})

	// Separate storage server (presigned GET must carry zero control-plane secret headers).
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agent-Secret") != "" {
			http.Error(w, "secret leaked to storage", http.StatusForbidden)
			return
		}
		if r.URL.Path != "/bucket/tools/packages/flash_firmware/1.4.2.tar.gz" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(tarBytes)
	}))
	defer s3Srv.Close()

	// Control-plane presign server enforcing backend/services/artifact_store_v2.py::_ROLE_REQUIRED_PREFIX[TOOL]="tools/".
	var requestedKey string
	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v2/artifacts/presign-download" {
			http.NotFound(w, r)
			return
		}
		role := r.URL.Query().Get("role")
		key := r.URL.Query().Get("object_key")
		requestedKey = key
		w.Header().Set("Content-Type", "application/json")
		if role != "tool" || !strings.HasPrefix(key, "tools/") {
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": nil,
				"error": map[string]any{
					"code":    "OBJECT_KEY_PREFIX_FORBIDDEN",
					"message": "role=tool requires key prefix 'tools/'",
				},
			})
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": map[string]any{
				"download_url": s3Srv.URL + "/bucket/" + key,
				"method":       "GET",
				"bucket":       "stp-v2",
				"object_key":   key,
				"ttl_seconds":  300,
			},
			"error": nil,
		})
	}))
	defer cpSrv.Close()

	objClient, err := objstore.NewClient(objstore.Config{
		ControlPlaneBaseURL: cpSrv.URL,
		AgentSecret:         "test-secret-do-not-leak",
		HostID:              "host-r1-01",
		TempDir:             t.TempDir(),
	})
	if err != nil {
		t.Fatalf("objstore.NewClient: %v", err)
	}

	scriptsRoot := t.TempDir()
	cache, err := NewCache(scriptsRoot, objClient)
	if err != nil {
		t.Fatalf("NewCache: %v", err)
	}

	sum := cache.SyncPackages(context.Background(), []natsclient.SyncPackagesItem{
		{Name: "flash_firmware", Version: "1.4.2", ExpectedSHA256: pkgSHA},
	})
	if sum.Failed != 0 || !sum.Changed || len(sum.Results) != 1 || sum.Results[0].Status != "installed" {
		t.Fatalf("SyncPackages via real objstore.Client failed: %+v", sum)
	}
	if requestedKey != "tools/packages/flash_firmware/1.4.2.tar.gz" {
		t.Fatalf("presign-download received key=%q, want tools/packages/flash_firmware/1.4.2.tar.gz", requestedKey)
	}
	pkgs := ScanInstalled(scriptsRoot)
	if len(pkgs) != 1 || pkgs[0].GetSha256() != pkgSHA {
		t.Fatalf("ScanInstalled mismatch after real objstore sync: %+v", pkgs)
	}
}

func TestU1AtomicSwapDirConcurrentReadersNoENOENT(t *testing.T) {
	parent := t.TempDir()
	dest := filepath.Join(parent, "1.0.0")
	if err := os.MkdirAll(dest, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dest, "run.py"), []byte("gen-0"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dest, VerifyMarkerFile), []byte(strings.Repeat("a", 64)+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	stop := make(chan struct{})
	var enoentCount atomic.Int64
	var otherErrCount atomic.Int64
	var wg sync.WaitGroup
	for w := 0; w < 4; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				select {
				case <-stop:
					return
				default:
				}
				b, err := os.ReadFile(filepath.Join(dest, "run.py"))
				if err != nil {
					if errors.Is(err, os.ErrNotExist) {
						enoentCount.Add(1)
					} else {
						otherErrCount.Add(1)
					}
					continue
				}
				if len(b) == 0 {
					otherErrCount.Add(1)
				}
				if _, err := os.ReadFile(filepath.Join(dest, VerifyMarkerFile)); err != nil {
					if errors.Is(err, os.ErrNotExist) {
						enoentCount.Add(1)
					} else {
						otherErrCount.Add(1)
					}
				}
			}
		}()
	}

	var swapErrs []error
	for gen := 1; gen <= 80; gen++ {
		tmpDir := filepath.Join(parent, fmt.Sprintf(".1.0.0.tmp-gen%d", gen))
		if err := os.MkdirAll(tmpDir, 0o755); err != nil {
			swapErrs = append(swapErrs, err)
			break
		}
		if err := os.WriteFile(filepath.Join(tmpDir, "run.py"), []byte(fmt.Sprintf("gen-%d", gen)), 0o644); err != nil {
			swapErrs = append(swapErrs, err)
			break
		}
		sha := strings.Repeat(fmt.Sprintf("%x", gen%16), 64)
		if err := os.WriteFile(filepath.Join(tmpDir, VerifyMarkerFile), []byte(sha+"\n"), 0o644); err != nil {
			swapErrs = append(swapErrs, err)
			break
		}
		if err := atomicSwapDir(parent, tmpDir, dest, "1.0.0"); err != nil {
			swapErrs = append(swapErrs, err)
			break
		}
	}
	close(stop)
	wg.Wait()

	if len(swapErrs) > 0 {
		t.Fatalf("atomicSwapDir errors: %v", swapErrs)
	}
	if n := enoentCount.Load(); n != 0 {
		t.Fatalf("concurrent readers observed ENOENT %d times during package swap (window not atomic)", n)
	}
	if n := otherErrCount.Load(); n != 0 {
		t.Fatalf("concurrent readers observed %d non-ENOENT errors during package swap", n)
	}
	// Parent dir must not retain .bak-* or .tmp-* entries.
	entries, err := os.ReadDir(parent)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), ".") {
			t.Fatalf("hidden staging/backup dir residue left: %s", e.Name())
		}
	}
}

func TestU1EnsurePackageUpgradeKeepsVerifiedMarker(t *testing.T) {
	tar1, sha1 := buildTarGzBytes(t, []tarSpec{
		{name: "run.py", typeflag: tar.TypeReg, body: "print('v1')", mode: 0o755},
	})
	tar2, sha2 := buildTarGzBytes(t, []tarSpec{
		{name: "run.py", typeflag: tar.TypeReg, body: "print('v2')", mode: 0o755},
	})
	key := "tools/packages/flash_firmware/9.9.9.tar.gz"
	dl := &fakeDownloader{objects: map[string][]byte{key: tar1}}
	root := t.TempDir()
	cache, err := NewCache(root, dl)
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	pkgDir, installed, err := cache.EnsurePackage(ctx, "flash_firmware", "9.9.9", sha1)
	if err != nil || !installed {
		t.Fatalf("initial EnsurePackage: installed=%v err=%v", installed, err)
	}
	if got, ok := readVerifyMarker(pkgDir); !ok || got != sha1 {
		t.Fatalf("initial marker mismatch: %s ok=%v", got, ok)
	}

	// Force same-version content refresh (different sha) to exercise swap on existing destDir.
	dl.objects[key] = tar2
	pkgDir2, installed2, err := cache.EnsurePackage(ctx, "flash_firmware", "9.9.9", sha2)
	if err != nil || !installed2 || pkgDir2 != pkgDir {
		t.Fatalf("upgrade EnsurePackage: pkgDir=%s installed=%v err=%v", pkgDir2, installed2, err)
	}
	if got, ok := readVerifyMarker(pkgDir); !ok || got != sha2 {
		t.Fatalf("upgraded marker mismatch: %s ok=%v", got, ok)
	}
	body, err := os.ReadFile(filepath.Join(pkgDir, "run.py"))
	if err != nil || string(body) != "print('v2')" {
		t.Fatalf("upgraded run.py mismatch: %q err=%v", body, err)
	}
	entries, err := os.ReadDir(filepath.Join(root, "flash_firmware"))
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Name() != "9.9.9" {
		t.Fatalf("unexpected entries in package parent after upgrade: %v", entries)
	}
	pkgs := ScanInstalled(root)
	if len(pkgs) != 1 || pkgs[0].GetSha256() != sha2 {
		t.Fatalf("ScanInstalled did not see upgraded marker: %+v", pkgs)
	}
}

func TestU1AtomicSwapDirMainPathExchangeAndCleanup(t *testing.T) {
	// Verify the host filesystem supports RENAME_EXCHANGE directly.
	probeA := filepath.Join(t.TempDir(), "a")
	probeB := filepath.Join(t.TempDir(), "b")
	if err := os.MkdirAll(probeA, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(probeB, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := exchangeDirsAtomic(probeA, probeB); err != nil {
		if errors.Is(err, syscall.ENOSYS) || errors.Is(err, syscall.EINVAL) {
			t.Skipf("filesystem does not support RENAME_EXCHANGE (%v); fallback covered by fallback tests", err)
		}
		t.Fatalf("probe exchangeDirsAtomic failed unexpectedly: %v", err)
	}

	parent := t.TempDir()
	dest := filepath.Join(parent, "3.0.0")
	tmpDir := filepath.Join(parent, ".3.0.0.tmp-new")
	if err := os.MkdirAll(dest, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dest, "old-only-canary.txt"), []byte("OLD"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dest, VerifyMarkerFile), []byte(strings.Repeat("1", 64)+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(tmpDir, 0o755); err != nil {
		t.Fatal(err)
	}
	newSHA := strings.Repeat("2", 64)
	if err := os.WriteFile(filepath.Join(tmpDir, "run.py"), []byte("new-version"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := writeVerifyMarker(tmpDir, newSHA); err != nil {
		t.Fatal(err)
	}

	usedExchange := false
	exchangeSpy := func(a, b string) error {
		usedExchange = true
		return exchangeDirsAtomic(a, b)
	}
	if err := atomicSwapDirWith(parent, tmpDir, dest, "3.0.0", exchangeSpy); err != nil {
		t.Fatalf("atomicSwapDirWith exchange failed: %v", err)
	}
	if !usedExchange {
		t.Fatal("expected exchangeFn (RENAME_EXCHANGE) to be used on main path")
	}
	if _, err := os.Lstat(tmpDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("tmpDir was not removed after RENAME_EXCHANGE (old dest content leaked at %s; err=%v)", tmpDir, err)
	}
	if _, err := os.Lstat(filepath.Join(dest, "old-only-canary.txt")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("old dest content still present in dest after exchange")
	}
	if got, ok := readVerifyMarker(dest); !ok || got != newSHA {
		t.Fatalf("marker after exchange = %s ok=%v, want %s", got, ok, newSHA)
	}
	entries, err := os.ReadDir(parent)
	if err != nil || len(entries) != 1 || entries[0].Name() != "3.0.0" {
		t.Fatalf("parent dir has unexpected residue: entries=%v err=%v", entries, err)
	}

	// Also verify public internal entry point atomicSwapDir uses exchange cleanly.
	tmpDir2 := filepath.Join(parent, ".3.0.0.tmp-new2")
	if err := os.MkdirAll(tmpDir2, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(tmpDir2, "run.py"), []byte("v3"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := atomicSwapDir(parent, tmpDir2, dest, "3.0.0"); err != nil {
		t.Fatalf("atomicSwapDir failed: %v", err)
	}
	if b, _ := os.ReadFile(filepath.Join(dest, "run.py")); string(b) != "v3" {
		t.Fatalf("atomicSwapDir dest content = %q, want v3", b)
	}
}

func TestU1AtomicSwapDirFallbackAndFirstInstallPaths(t *testing.T) {
	for _, errno := range []syscall.Errno{syscall.ENOSYS, syscall.EINVAL} {
		t.Run(fmt.Sprintf("errno-%d", int(errno)), func(t *testing.T) {
			parent := t.TempDir()
			dest := filepath.Join(parent, "1.2.3")
			tmpDir := filepath.Join(parent, ".1.2.3.tmp-x")
			if err := os.MkdirAll(dest, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dest, "run.py"), []byte("old"), 0o644); err != nil {
				t.Fatal(err)
			}
			if err := os.MkdirAll(tmpDir, 0o755); err != nil {
				t.Fatal(err)
			}
			newSHA := strings.Repeat("c", 64)
			if err := os.WriteFile(filepath.Join(tmpDir, "run.py"), []byte("new"), 0o644); err != nil {
				t.Fatal(err)
			}
			if err := writeVerifyMarker(tmpDir, newSHA); err != nil {
				t.Fatal(err)
			}

			called := false
			err := atomicSwapDirWith(parent, tmpDir, dest, "1.2.3", func(a, b string) error {
				called = true
				return errno
			})
			if err != nil {
				t.Fatalf("fallback for %v failed: %v", errno, err)
			}
			if !called {
				t.Fatal("exchangeFn was not tried before fallback")
			}
			if got, ok := readVerifyMarker(dest); !ok || got != newSHA {
				t.Fatalf("fallback marker mismatch: %s ok=%v", got, ok)
			}
			if b, _ := os.ReadFile(filepath.Join(dest, "run.py")); string(b) != "new" {
				t.Fatalf("fallback run.py = %q, want new", b)
			}
			if _, err := os.Lstat(tmpDir); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("tmpDir not consumed in fallback (err=%v)", err)
			}
			entries, _ := os.ReadDir(parent)
			if len(entries) != 1 || entries[0].Name() != "1.2.3" {
				t.Fatalf("fallback left backup residue: %v", entries)
			}
		})
	}

	t.Run("non-ENOSYS/EINVAL exchange error must not fall back", func(t *testing.T) {
		parent := t.TempDir()
		dest := filepath.Join(parent, "1.0.1")
		tmpDir := filepath.Join(parent, ".1.0.1.tmp-x")
		if err := os.MkdirAll(dest, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dest, "run.py"), []byte("keep-old"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(tmpDir, 0o755); err != nil {
			t.Fatal(err)
		}
		err := atomicSwapDirWith(parent, tmpDir, dest, "1.0.1", func(a, b string) error { return syscall.EACCES })
		if !errors.Is(err, syscall.EACCES) {
			t.Fatalf("expected EACCES propagated, got %v", err)
		}
		if b, _ := os.ReadFile(filepath.Join(dest, "run.py")); string(b) != "keep-old" {
			t.Fatalf("dest modified after non-fallback exchange error: %q", b)
		}
	})

	t.Run("first install when dest absent renames directly without exchange", func(t *testing.T) {
		parent := t.TempDir()
		dest := filepath.Join(parent, "0.1.0")
		tmpDir := filepath.Join(parent, ".0.1.0.tmp-x")
		if err := os.MkdirAll(tmpDir, 0o755); err != nil {
			t.Fatal(err)
		}
		sha := strings.Repeat("d", 64)
		if err := writeVerifyMarker(tmpDir, sha); err != nil {
			t.Fatal(err)
		}
		err := atomicSwapDirWith(parent, tmpDir, dest, "0.1.0", func(a, b string) error {
			t.Errorf("exchangeFn must not be called when destDir does not exist")
			return errors.New("unexpected exchange")
		})
		if err != nil {
			t.Fatalf("first install failed: %v", err)
		}
		if got, ok := readVerifyMarker(dest); !ok || got != sha {
			t.Fatalf("first install marker mismatch: %s ok=%v", got, ok)
		}
		// Also via public entry point on a fresh dir.
		dest2 := filepath.Join(parent, "0.2.0")
		tmp2 := filepath.Join(parent, ".0.2.0.tmp-y")
		if err := os.MkdirAll(tmp2, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := atomicSwapDir(parent, tmp2, dest2, "0.2.0"); err != nil {
			t.Fatalf("atomicSwapDir first install failed: %v", err)
		}
	})

	t.Run("fallback restores previous dest on rename failure", func(t *testing.T) {
		parent := t.TempDir()
		shmTmp, err := os.MkdirTemp("/dev/shm", "pkgcache-xdev-*")
		if err != nil {
			t.Skipf("/dev/shm unavailable for cross-device test: %v", err)
		}
		defer os.RemoveAll(shmTmp)
		var stParent, stShm syscall.Stat_t
		if err := syscall.Stat(parent, &stParent); err != nil {
			t.Fatal(err)
		}
		if err := syscall.Stat(shmTmp, &stShm); err != nil {
			t.Fatal(err)
		}
		if stParent.Dev == stShm.Dev {
			t.Skip("/dev/shm is on same filesystem as parent; cannot trigger EXDEV")
		}
		tmpDir := filepath.Join(shmTmp, "newpkg")
		if err := os.MkdirAll(tmpDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(tmpDir, "run.py"), []byte("cross-dev-new"), 0o644); err != nil {
			t.Fatal(err)
		}
		dest := filepath.Join(parent, "5.0.0")
		if err := os.MkdirAll(dest, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dest, "run.py"), []byte("original-dest"), 0o644); err != nil {
			t.Fatal(err)
		}
		err = atomicSwapDirWith(parent, tmpDir, dest, "5.0.0", func(a, b string) error { return syscall.ENOSYS })
		if err == nil {
			t.Fatal("expected cross-device rename failure, got nil")
		}
		if b, _ := os.ReadFile(filepath.Join(dest, "run.py")); string(b) != "original-dest" {
			t.Fatalf("previous dest was not restored after failed promote: %q", b)
		}
		entries, _ := os.ReadDir(parent)
		if len(entries) != 1 || entries[0].Name() != "5.0.0" {
			t.Fatalf("backup dir residue left after restore: %v", entries)
		}
	})
}
