package objstore

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestValidateObjectKeyAndSHA256(t *testing.T) {
	// R3: Must match backend/core/object_store.py::_SAFE_KEY_SEGMENT_RE (`^[A-Za-z0-9._:@+=-]+$`).
	for _, good := range []string{
		"runs/1001/SER01/db.fatal.01.zst",
		"tools/flash_firmware@1.4.2.zst",
		"runs/1001/198.51.100.5:5555/db.01.zst",
		"runs/1001/198=2E51=2E100=2E5=3A5555/db.01.zst",
		"firmware/V2+build123/img.zst",
	} {
		if got, err := ValidateObjectKey(good); err != nil || got != good {
			t.Fatalf("valid key %q failed: (%q, %v)", good, got, err)
		}
	}
	for _, bad := range []string{
		"",
		"/etc/passwd",
		"runs/1001/",
		"runs/../secret",
		"runs//1001/a",
		"runs\\1001\\a",
		"runs/1001/bad name.zst",
	} {
		if _, err := ValidateObjectKey(bad); !errors.Is(err, ErrInvalidObjectKey) {
			t.Fatalf("ValidateObjectKey(%q) = %v, want ErrInvalidObjectKey", bad, err)
		}
	}

	if got, err := ValidateSHA256(strings.Repeat("AB", 32)); err != nil || got != strings.Repeat("ab", 32) {
		t.Fatalf("ValidateSHA256 valid failed: (%q, %v)", got, err)
	}
	if _, err := ValidateSHA256("not-a-sha"); !errors.Is(err, ErrInvalidSHA256) {
		t.Fatalf("expected ErrInvalidSHA256")
	}
}

func TestUploadFileZstdDownloadAtomicAndZeroSecretLeakage(t *testing.T) {
	var mu sync.Mutex
	stored := map[string][]byte{}
	s3SawSecret := false
	cpSawSecret := false
	var lastComplete CompleteUploadRequest

	// 1. Mock S3 / SeaweedFS server (presigned target).
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agent-Secret") != "" {
			mu.Lock()
			s3SawSecret = true
			mu.Unlock()
		}
		key := strings.TrimPrefix(r.URL.Path, "/bucket/")
		switch r.Method {
		case http.MethodPut:
			if r.ContentLength <= 0 {
				http.Error(w, "missing Content-Length", http.StatusLengthRequired)
				return
			}
			body, err := io.ReadAll(r.Body)
			if err != nil {
				http.Error(w, err.Error(), http.StatusInternalServerError)
				return
			}
			mu.Lock()
			stored[key] = body
			mu.Unlock()
			sum := sha256.Sum256(body)
			w.Header().Set("ETag", `"`+hex.EncodeToString(sum[:8])+`"`)
			w.WriteHeader(http.StatusOK)
		case http.MethodGet:
			mu.Lock()
			data, ok := stored[key]
			mu.Unlock()
			if !ok {
				http.NotFound(w, r)
				return
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(data)
		default:
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		}
	}))
	defer s3Srv.Close()

	// 2. Mock control-plane /api/v2/artifacts/* API.
	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Agent-Secret") == "test-agent-secret" {
			mu.Lock()
			cpSawSecret = true
			mu.Unlock()
		} else {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/v2/artifacts/presign-upload":
			var req PresignUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": PresignUploadResponse{
					UploadURL:  s3Srv.URL + "/bucket/" + req.ObjectKey,
					Method:     "PUT",
					Bucket:     "stp-evidence",
					ObjectKey:  req.ObjectKey,
					ExpiresAt:  time.Now().Add(15 * time.Minute).UTC(),
					TTLSeconds: 900,
					MaxBytes:   64 * 1024 * 1024,
				},
				"error": nil,
			})
		case "/api/v2/artifacts/complete-upload":
			var req CompleteUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			mu.Lock()
			lastComplete = req
			data, ok := stored[req.ObjectKey]
			mu.Unlock()
			if !ok || int64(len(data)) != req.ExpectedSizeBytes {
				http.Error(w, "size mismatch", http.StatusConflict)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": CompleteUploadResponse{
					Verified:       true,
					Bucket:         "stp-evidence",
					ObjectKey:      req.ObjectKey,
					SizeBytes:      int64(len(data)),
					ETag:           "etag-ok",
					ExpectedSHA256: req.ExpectedSHA256,
					ZstdVerified:   req.ZstdVerified,
					VerifiedAt:     time.Now().UTC(),
				},
				"error": nil,
			})
		case "/api/v2/artifacts/presign-download":
			key := r.URL.Query().Get("object_key")
			if key == "runs/1001/locked.zst" {
				// R2: Real backend/api/response.py::err() envelope shape on logical error.
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data": nil,
					"error": map[string]string{
						"code":    "OBJECT_LOCKED",
						"message": "upload rejected by policy",
					},
				})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": PresignDownloadResponse{
					DownloadURL: s3Srv.URL + "/bucket/" + key,
					Method:      "GET",
					Bucket:      "stp-evidence",
					ObjectKey:   key,
					ExpiresAt:   time.Now().Add(15 * time.Minute).UTC(),
					TTLSeconds:  900,
				},
				"error": nil,
			})
		default:
			http.NotFound(w, r)
		}
	}))
	defer cpSrv.Close()

	customTempDir := filepath.Join(t.TempDir(), "hdd-staging")
	client, err := NewClient(Config{
		ControlPlaneBaseURL: cpSrv.URL,
		AgentSecret:         "test-agent-secret",
		HostID:              "host-obj-01",
		TempDir:             customTempDir,
	})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	// Create a ~256 KiB repetitive log file to verify real zstd compression + streaming upload.
	rawContent := bytes.Repeat([]byte("AEE_CRASH_TRACE_LINE_0123456789\n"), 8192)
	srcPath := filepath.Join(t.TempDir(), "db.fatal.01.txt")
	if err := os.WriteFile(srcPath, rawContent, 0o644); err != nil {
		t.Fatalf("write src: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	runID := int64(1001)
	jobID := int64(5001)
	epoch := uint64(2)
	token := uint64(42)
	upRes, err := client.UploadFileZstd(ctx, srcPath, UploadMetadata{
		Role:              RoleEvidence,
		ObjectKey:         "runs/1001/SER01/db.fatal.01.zst",
		PlanRunID:         &runID,
		JobID:             &jobID,
		ExecutionEpoch:    &epoch,
		LeaseFencingToken: &token,
	})
	if err != nil {
		t.Fatalf("UploadFileZstd: %v", err)
	}
	if !upRes.Completion.Verified || !upRes.Completion.ZstdVerified {
		t.Fatalf("unexpected completion: %+v", upRes.Completion)
	}
	if upRes.Compressed.Bytes >= int64(len(rawContent)) {
		t.Fatalf("expected zstd compression shrink: compressed=%d raw=%d", upRes.Compressed.Bytes, len(rawContent))
	}

	mu.Lock()
	leakedToS3 := s3SawSecret
	sentToCP := cpSawSecret
	compReq := lastComplete
	mu.Unlock()
	if !sentToCP {
		t.Fatalf("expected X-Agent-Secret sent to control plane")
	}
	if leakedToS3 {
		t.Fatalf("SECURITY VIOLATION: X-Agent-Secret leaked to presigned S3 URL")
	}
	if !compReq.ZstdVerified || compReq.ExecutionEpoch == nil || *compReq.ExecutionEpoch != 2 {
		t.Fatalf("unexpected complete-upload payload: %+v", compReq)
	}

	// Download back atomically with expected SHA-256 and decompress via pure-Go zstd.
	dlPath := filepath.Join(t.TempDir(), "nested", "downloaded.zst")
	dlRes, err := client.DownloadFile(ctx, RoleEvidence, "runs/1001/SER01/db.fatal.01.zst", dlPath, upRes.Compressed.SHA256Hex)
	if err != nil {
		t.Fatalf("DownloadFile: %v", err)
	}
	if dlRes.Bytes != upRes.Compressed.Bytes || dlRes.SHA256Hex != upRes.Compressed.SHA256Hex {
		t.Fatalf("download stats mismatch: got=%+v want=%+v", dlRes, upRes.Compressed)
	}
	zstFile, err := os.Open(dlPath)
	if err != nil {
		t.Fatalf("open downloaded zst: %v", err)
	}
	defer zstFile.Close()
	var decompressed bytes.Buffer
	if _, err := DecompressZstd(ctx, zstFile, &decompressed); err != nil {
		t.Fatalf("DecompressZstd: %v", err)
	}
	if !bytes.Equal(decompressed.Bytes(), rawContent) {
		t.Fatalf("decompressed content mismatch (got %d bytes, want %d bytes)", decompressed.Len(), len(rawContent))
	}

	// Wrong expected SHA-256 must fail with ErrChecksumMismatch and leave ZERO file at badDest.
	badDest := filepath.Join(t.TempDir(), "should-not-exist.zst")
	if _, err := client.DownloadFile(ctx, RoleEvidence, "runs/1001/SER01/db.fatal.01.zst", badDest, strings.Repeat("0", 64)); !errors.Is(err, ErrChecksumMismatch) {
		t.Fatalf("expected ErrChecksumMismatch, got %v", err)
	}
	if _, statErr := os.Stat(badDest); !errors.Is(statErr, os.ErrNotExist) {
		t.Fatalf("corrupt download left file at %q (stat err=%v)", badDest, statErr)
	}

	// Presigned S3 redirect must be refused (returns HTTPStatusError 302 rather than following).
	redirSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, s3Srv.URL+"/bucket/other", http.StatusFound)
	}))
	defer redirSrv.Close()
	var sink bytes.Buffer
	_, err = client.GetStream(ctx, redirSrv.URL+"/redirect", &sink, "")
	var httpErr *HTTPStatusError
	if !errors.As(err, &httpErr) || httpErr.StatusCode != http.StatusFound {
		t.Fatalf("expected HTTPStatusError(302) on presigned redirect, got %v", err)
	}

	// R2: Real backend/api/response.py logical error envelope must surface *APIErrorDetail.
	_, err = client.PresignDownload(ctx, RoleEvidence, "runs/1001/locked.zst", 0)
	var apiErr *APIErrorDetail
	if !errors.As(err, &apiErr) || apiErr.Code != "OBJECT_LOCKED" || apiErr.Message != "upload rejected by policy" {
		t.Fatalf("R2 expected APIErrorDetail(OBJECT_LOCKED), got %v", err)
	}
}

// TestLiveRehearsalPresignedZstdTransfer runs an opt-in streaming zstd PUT+GET
// integrity check against live presigned URLs (e.g. SeaweedFS 4.57 on rehearsal host).
func TestLiveRehearsalPresignedZstdTransfer(t *testing.T) {
	putURL := os.Getenv("STP_V2_LIVE_PUT_URL")
	getURL := os.Getenv("STP_V2_LIVE_GET_URL")
	if putURL == "" || getURL == "" {
		t.Skip("set STP_V2_LIVE_PUT_URL and STP_V2_LIVE_GET_URL to run live object-store rehearsal test")
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	client, err := NewClient(Config{})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	// Build a 2 MiB sample payload, compress with pure-Go zstd, PUT, GET+SHA256, decompress & compare.
	raw := bytes.Repeat([]byte("STP_V2_LIVE_REHEARSAL_LOG_LINE_0123456789ABCDEF\n"), 43691)
	tmpDir := t.TempDir()
	srcPath := filepath.Join(tmpDir, "sample.log")
	zstPath := filepath.Join(tmpDir, "sample.log.zst")
	if err := os.WriteFile(srcPath, raw, 0o644); err != nil {
		t.Fatalf("write sample: %v", err)
	}
	comp, err := CompressFileZstd(ctx, srcPath, zstPath)
	if err != nil {
		t.Fatalf("CompressFileZstd: %v", err)
	}

	f, err := os.Open(zstPath)
	if err != nil {
		t.Fatalf("open zst: %v", err)
	}
	etag, err := client.PutStream(ctx, putURL, f, comp.Bytes, "application/zstd")
	_ = f.Close()
	if err != nil {
		t.Fatalf("live PutStream: %v", err)
	}
	t.Logf("live PUT ok: raw=%d zst=%d sha256=%s etag=%q", len(raw), comp.Bytes, comp.SHA256Hex[:12], etag)

	var downloaded bytes.Buffer
	got, err := client.GetStream(ctx, getURL, &downloaded, comp.SHA256Hex)
	if err != nil {
		t.Fatalf("live GetStream: %v", err)
	}
	if got.Bytes != comp.Bytes || got.SHA256Hex != comp.SHA256Hex {
		t.Fatalf("live GET stats mismatch: got=%+v want=%+v", got, comp)
	}

	var restored bytes.Buffer
	if _, err := DecompressZstd(ctx, bytes.NewReader(downloaded.Bytes()), &restored); err != nil {
		t.Fatalf("live DecompressZstd: %v", err)
	}
	if !bytes.Equal(restored.Bytes(), raw) {
		t.Fatalf("live restored payload mismatch: got %d bytes, want %d bytes", restored.Len(), len(raw))
	}
}
