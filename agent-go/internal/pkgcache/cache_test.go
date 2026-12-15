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
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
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
