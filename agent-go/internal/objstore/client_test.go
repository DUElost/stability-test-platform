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

func TestU1CPClientRedirectNeverLeaksSecret(t *testing.T) {
	var mu sync.Mutex
	targetHits := 0
	leakedSecret := ""

	targetSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		targetHits++
		if s := r.Header.Get("X-Agent-Secret"); s != "" {
			leakedSecret = s
		}
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte("{}"))
	}))
	defer targetSrv.Close()

	for _, statusCode := range []int{http.StatusFound, http.StatusTemporaryRedirect} {
		t.Run(http.StatusText(statusCode), func(t *testing.T) {
			mu.Lock()
			targetHits = 0
			leakedSecret = ""
			mu.Unlock()

			cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				http.Redirect(w, r, targetSrv.URL+"/steal", statusCode)
			}))
			defer cpSrv.Close()

			t.Run("default cpClient", func(t *testing.T) {
				c, err := NewClient(Config{
					ControlPlaneBaseURL: cpSrv.URL,
					AgentSecret:         "cp-secret-should-never-leak",
				})
				if err != nil {
					t.Fatal(err)
				}
				_, err = c.PresignDownload(context.Background(), RoleFirmware, "firmware/fw/1.0.bin", 60)
				if err == nil {
					t.Fatal("expected error on control-plane redirect, got nil")
				}
				mu.Lock()
				defer mu.Unlock()
				if leakedSecret != "" || targetHits != 0 {
					t.Fatalf("SECURITY VIOLATION: redirect target got hits=%d secret=%q", targetHits, leakedSecret)
				}
			})

			t.Run("injected ControlPlaneClient without CheckRedirect", func(t *testing.T) {
				injected := &http.Client{Timeout: 5 * time.Second}
				c, err := NewClient(Config{
					ControlPlaneBaseURL: cpSrv.URL,
					AgentSecret:         "cp-secret-should-never-leak",
					ControlPlaneClient:  injected,
				})
				if err != nil {
					t.Fatal(err)
				}
				_, err = c.PresignDownload(context.Background(), RoleFirmware, "firmware/fw/1.0.bin", 60)
				if err == nil {
					t.Fatal("expected error on redirect with injected client, got nil")
				}
				mu.Lock()
				defer mu.Unlock()
				if leakedSecret != "" || targetHits != 0 {
					t.Fatalf("SECURITY VIOLATION (injected client): redirect target got hits=%d secret=%q", targetHits, leakedSecret)
				}
				if injected.CheckRedirect != nil {
					t.Fatal("NewClient must not mutate caller's http.Client in place")
				}
			})
		})
	}
}

func TestU1GetStreamByteLimitAndDefaultBaseline(t *testing.T) {
	if DefaultMaxDownloadBytes < int64(4*1024*1024*1024) {
		t.Fatalf("DefaultMaxDownloadBytes = %d, want >= 4 GiB (control-plane stp_v2_object_store_max_upload_bytes)", DefaultMaxDownloadBytes)
	}
	defClient, err := NewClient(Config{})
	if err != nil {
		t.Fatal(err)
	}
	if defClient.maxDownloadBytes != DefaultMaxDownloadBytes || defClient.maxDownloadBytes < int64(4*1024*1024*1024) {
		t.Fatalf("default client maxDownloadBytes = %d, want %d (>= 4 GiB)", defClient.maxDownloadBytes, DefaultMaxDownloadBytes)
	}

	exactBody := bytes.Repeat([]byte("E"), 1024)
	overBody := bytes.Repeat([]byte("O"), 1025)
	sumExact := sha256.Sum256(exactBody)
	sumExactHex := hex.EncodeToString(sumExact[:])

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/exact":
			_, _ = w.Write(exactBody)
		case "/over":
			_, _ = w.Write(overBody)
		case "/chunked-over":
			w.Header().Set("Content-Type", "application/octet-stream")
			w.(http.Flusher).Flush()
			_, _ = w.Write(bytes.Repeat([]byte("C"), 4096))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	c, err := NewClient(Config{MaxDownloadBytes: 1024})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()

	var okBuf bytes.Buffer
	res, err := c.GetStream(ctx, srv.URL+"/exact", &okBuf, sumExactHex)
	if err != nil || res.Bytes != 1024 || okBuf.Len() != 1024 {
		t.Fatalf("exact-limit download must succeed: res=%+v len=%d err=%v", res, okBuf.Len(), err)
	}

	var overBuf bytes.Buffer
	_, err = c.GetStream(ctx, srv.URL+"/over", &overBuf, "")
	if !errors.Is(err, ErrObjectTooLarge) {
		t.Fatalf("over-limit GetStream err = %v, want ErrObjectTooLarge", err)
	}
	if overBuf.Len() > 1024 {
		t.Fatalf("GetStream wrote %d bytes to dst, exceeding max 1024", overBuf.Len())
	}

	var chunkBuf bytes.Buffer
	_, err = c.GetStream(ctx, srv.URL+"/chunked-over", &chunkBuf, "")
	if !errors.Is(err, ErrObjectTooLarge) {
		t.Fatalf("chunked over-limit GetStream err = %v, want ErrObjectTooLarge", err)
	}
	if chunkBuf.Len() > 1024 {
		t.Fatalf("chunked GetStream wrote %d bytes to dst, exceeding max 1024", chunkBuf.Len())
	}
}

func TestU1DownloadFileLimitCleansTempAndPreservesDest(t *testing.T) {
	bigPayload := bytes.Repeat([]byte("F"), 8192)
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(bigPayload)
	}))
	defer s3Srv.Close()

	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"data": PresignDownloadResponse{
				DownloadURL: s3Srv.URL + "/big",
				Method:      "GET",
				Bucket:      "b",
				ObjectKey:   "firmware/big/1.0.bin",
				ExpiresAt:   time.Now().Add(time.Minute).UTC(),
				TTLSeconds:  60,
			},
			"error": nil,
		})
	}))
	defer cpSrv.Close()

	c, err := NewClient(Config{
		ControlPlaneBaseURL: cpSrv.URL,
		AgentSecret:         "secret",
		MaxDownloadBytes:    1024,
	})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()

	// Case 1: dest does not exist -> nothing left on disk, no temp files.
	dir1 := filepath.Join(t.TempDir(), "out1")
	dest1 := filepath.Join(dir1, "fw.bin")
	if _, err := c.DownloadFile(ctx, RoleFirmware, "firmware/big/1.0.bin", dest1, ""); !errors.Is(err, ErrObjectTooLarge) {
		t.Fatalf("DownloadFile over-limit err = %v, want ErrObjectTooLarge", err)
	}
	if _, err := os.Stat(dest1); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("over-limit DownloadFile left dest file (err=%v)", err)
	}
	if entries, err := os.ReadDir(dir1); err != nil || len(entries) != 0 {
		t.Fatalf("over-limit DownloadFile left temp files: entries=%v err=%v", entries, err)
	}

	// Case 2: pre-existing dest is preserved and no .stp-dl-* temp files leak.
	dir2 := filepath.Join(t.TempDir(), "out2")
	if err := os.MkdirAll(dir2, 0o755); err != nil {
		t.Fatal(err)
	}
	dest2 := filepath.Join(dir2, "fw.bin")
	if err := os.WriteFile(dest2, []byte("PREVIOUS-GOOD"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := c.DownloadFile(ctx, RoleFirmware, "firmware/big/1.0.bin", dest2, ""); !errors.Is(err, ErrObjectTooLarge) {
		t.Fatalf("DownloadFile over-limit (existing dest) err = %v, want ErrObjectTooLarge", err)
	}
	got, err := os.ReadFile(dest2)
	if err != nil || string(got) != "PREVIOUS-GOOD" {
		t.Fatalf("pre-existing dest was clobbered: %q err=%v", got, err)
	}
	entries, err := os.ReadDir(dir2)
	if err != nil || len(entries) != 1 || entries[0].Name() != "fw.bin" {
		t.Fatalf("temporary download files not cleaned up: entries=%v err=%v", entries, err)
	}
}

func TestU1DecompressZstdBoundedAndSignatureCompatible(t *testing.T) {
	ctx := context.Background()
	raw := bytes.Repeat([]byte("zstd-bounded-payload-line-0123456789"), 2048) // ~74 KiB uncompressed
	srcPath := filepath.Join(t.TempDir(), "sample.log")
	zstPath := srcPath + ".zst"
	if err := os.WriteFile(srcPath, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := CompressFileZstd(ctx, srcPath, zstPath); err != nil {
		t.Fatal(err)
	}
	zstBytes, err := os.ReadFile(zstPath)
	if err != nil {
		t.Fatal(err)
	}

	// Original public signature remains intact and bounded under default (>= 4 GiB) limit.
	var plain bytes.Buffer
	n, err := DecompressZstd(ctx, bytes.NewReader(zstBytes), &plain)
	if err != nil || int(n) != len(raw) || !bytes.Equal(plain.Bytes(), raw) {
		t.Fatalf("DecompressZstd compatibility failed: n=%d err=%v", n, err)
	}

	// Bounded variant: exact limit succeeds, over-limit aborts without exceeding cap.
	var exact bytes.Buffer
	nExact, err := DecompressZstdLimited(ctx, bytes.NewReader(zstBytes), &exact, int64(len(raw)))
	if err != nil || nExact != int64(len(raw)) || !bytes.Equal(exact.Bytes(), raw) {
		t.Fatalf("DecompressZstdLimited exact limit failed: n=%d err=%v", nExact, err)
	}

	maxOut := 4096
	var limited bytes.Buffer
	nLim, err := DecompressZstdLimited(ctx, bytes.NewReader(zstBytes), &limited, int64(maxOut))
	if !errors.Is(err, ErrObjectTooLarge) {
		t.Fatalf("DecompressZstdLimited over-limit err = %v, want ErrObjectTooLarge", err)
	}
	if limited.Len() > maxOut || nLim > int64(maxOut) {
		t.Fatalf("DecompressZstdLimited wrote too much: dst=%d n=%d max=%d", limited.Len(), nLim, maxOut)
	}

	// maxBytes <= 0 falls back to default bound (must still be finite and >= 4 GiB).
	var defOut bytes.Buffer
	if _, err := DecompressZstdLimited(ctx, bytes.NewReader(zstBytes), &defOut, 0); err != nil {
		t.Fatalf("DecompressZstdLimited default limit on small payload failed: %v", err)
	}
}

type rawRoundTripFunc func(*http.Request) (*http.Response, error)

func (f rawRoundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

type rawUploadMock struct {
	mu            sync.Mutex
	presignCount  int
	completeCount int
	putCount      int
	putTypes      map[string]string
	putData       map[string][]byte
	completeReqs  []CompleteUploadRequest
	presignReqs   []PresignUploadRequest
	s3SawSecret   bool
	verified      bool
	grantMaxBytes int64
}

func newRawUploadMock(t *testing.T) (*rawUploadMock, *httptest.Server) {
	t.Helper()
	m := &rawUploadMock{
		putTypes: make(map[string]string),
		putData:  make(map[string][]byte),
		verified: true,
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasPrefix(r.URL.Path, "/bucket/"):
			m.mu.Lock()
			m.putCount++
			if r.Header.Get("X-Agent-Secret") != "" {
				m.s3SawSecret = true
			}
			m.mu.Unlock()
			if r.Method != http.MethodPut {
				http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
				return
			}
			body, err := io.ReadAll(r.Body)
			if err != nil {
				http.Error(w, "read error", http.StatusInternalServerError)
				return
			}
			key := strings.TrimPrefix(r.URL.Path, "/bucket/")
			m.mu.Lock()
			m.putData[key] = body
			m.putTypes[key] = r.Header.Get("Content-Type")
			m.mu.Unlock()
			sum := sha256.Sum256(body)
			w.Header().Set("ETag", "\""+hex.EncodeToString(sum[:8])+"\"")
			w.WriteHeader(http.StatusOK)
		case r.URL.Path == "/api/v2/artifacts/presign-upload":
			if r.Header.Get("X-Agent-Secret") != "raw-test-secret" {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
			var req PresignUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, "bad json", http.StatusBadRequest)
				return
			}
			m.mu.Lock()
			m.presignCount++
			m.presignReqs = append(m.presignReqs, req)
			grantMax := m.grantMaxBytes
			m.mu.Unlock()
			if grantMax <= 0 {
				grantMax = 64 * 1024 * 1024
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": PresignUploadResponse{
					UploadURL:  "http://" + r.Host + "/bucket/" + req.ObjectKey,
					Method:     http.MethodPut,
					Bucket:     "stp-custom-artifacts",
					ObjectKey:  req.ObjectKey,
					ExpiresAt:  time.Now().Add(10 * time.Minute).UTC(),
					TTLSeconds: 900,
					MaxBytes:   grantMax,
				},
				"error": nil,
			})
		case r.URL.Path == "/api/v2/artifacts/complete-upload":
			if r.Header.Get("X-Agent-Secret") != "raw-test-secret" {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
			var req CompleteUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, "bad json", http.StatusBadRequest)
				return
			}
			m.mu.Lock()
			m.completeCount++
			m.completeReqs = append(m.completeReqs, req)
			verified := m.verified
			data, ok := m.putData[req.ObjectKey]
			m.mu.Unlock()
			if !ok || int64(len(data)) != req.ExpectedSizeBytes {
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data": nil,
					"error": map[string]string{
						"code":    "OBJECT_SIZE_MISMATCH",
						"message": "stored size mismatch",
					},
				})
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": CompleteUploadResponse{
					Verified:       verified,
					Bucket:         "stp-custom-artifacts",
					ObjectKey:      req.ObjectKey,
					SizeBytes:      int64(len(data)),
					ETag:           "raw-etag",
					ExpectedSHA256: req.ExpectedSHA256,
					ZstdVerified:   req.ZstdVerified,
					VerifiedAt:     time.Now().UTC(),
				},
				"error": nil,
			})
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(srv.Close)
	return m, srv
}

func (m *rawUploadMock) counts() (int, int, int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.presignCount, m.putCount, m.completeCount
}

func TestUploadFileRawMIMEStreamingSHAAndNoTempCopy(t *testing.T) {
	m, srv := newRawUploadMock(t)
	tmpDir := t.TempDir()
	cfgTemp := filepath.Join(tmpDir, "objstore-staging")
	if err := os.MkdirAll(cfgTemp, 0o700); err != nil {
		t.Fatal(err)
	}
	c, err := NewClient(Config{
		ControlPlaneBaseURL: srv.URL,
		AgentSecret:         "raw-test-secret",
		HostID:              "host-raw-01",
		TempDir:             cfgTemp,
	})
	if err != nil {
		t.Fatal(err)
	}

	// Build >64 KiB patterned payload to exercise 64 KiB streaming SHA-256 across chunks.
	payload := make([]byte, 180*1024+37)
	for i := range payload {
		payload[i] = byte((i*31 + i/1024) % 251)
	}

	cases := []struct {
		name     string
		fileName string
		wantMIME string
		content  []byte
	}{
		{"hprof", "leak_systemui_01.hprof", "application/octet-stream", payload},
		{"txt", "meminfo_heap.txt", "text/plain; charset=utf-8", payload[:65536+11]},
		{"jsonl", "freeze_recovery_events.jsonl", "text/plain; charset=utf-8", payload[:70001]},
	}
	planRunID := int64(808)
	jobID := int64(101)
	epoch := uint64(3)
	lease := uint64(99)

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := filepath.Join(tmpDir, tc.fileName)
			content := tc.content
			if err := os.WriteFile(p, content, 0o600); err != nil {
				t.Fatal(err)
			}
			key := "custom-artifacts/808/jobs/101/steps/s4c-mem_12345678/" + tc.fileName
			res, err := c.UploadFileRaw(context.Background(), p, UploadMetadata{
				Role:              RoleCustomArtifact,
				ObjectKey:         key,
				PlanRunID:         &planRunID,
				JobID:             &jobID,
				ExecutionEpoch:    &epoch,
				LeaseFencingToken: &lease,
			})
			if err != nil {
				t.Fatalf("UploadFileRaw: %v", err)
			}
			sum := sha256.Sum256(content)
			wantSHA := hex.EncodeToString(sum[:])
			if res.Raw.Bytes != int64(len(content)) || res.Raw.SHA256Hex != wantSHA || !res.Completion.Verified || res.Completion.ZstdVerified {
				t.Fatalf("unexpected result: %+v", res)
			}
			m.mu.Lock()
			defer m.mu.Unlock()
			if got := m.putTypes[key]; got != tc.wantMIME {
				t.Fatalf("PUT Content-Type = %q, want %q", got, tc.wantMIME)
			}
			if got := m.putData[key]; !bytes.Equal(got, content) {
				t.Fatalf("S3 stored bytes mismatch: got %d want %d", len(got), len(content))
			}
			lastComplete := m.completeReqs[len(m.completeReqs)-1]
			if lastComplete.ZstdVerified || lastComplete.ExpectedSHA256 != wantSHA ||
				lastComplete.ExpectedSizeBytes != int64(len(content)) || lastComplete.Role != RoleCustomArtifact ||
				lastComplete.PlanRunID == nil || *lastComplete.PlanRunID != planRunID ||
				lastComplete.JobID == nil || *lastComplete.JobID != jobID {
				t.Fatalf("unexpected CompleteUploadRequest: %+v", lastComplete)
			}
			if m.s3SawSecret {
				t.Fatal("X-Agent-Secret leaked to S3 presigned PUT")
			}
		})
	}

	entries, err := os.ReadDir(cfgTemp)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("UploadFileRaw must not create local temp copies in TempDir, found %d entries", len(entries))
	}
}

func TestUploadFileRawRejectsNonRegularZeroAndTempNames(t *testing.T) {
	m, srv := newRawUploadMock(t)
	c, err := NewClient(Config{
		ControlPlaneBaseURL: srv.URL,
		AgentSecret:         "raw-test-secret",
		HostID:              "host-raw-02",
		MaxUploadBytes:      1024,
	})
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	writeFile := func(name string, size int) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, bytes.Repeat([]byte("a"), size), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}

	goodTarget := writeFile("real.txt", 32)
	symFile := filepath.Join(dir, "link.txt")
	if err := os.Symlink(goodTarget, symFile); err != nil {
		t.Fatal(err)
	}
	subDir := filepath.Join(dir, "subdir")
	if err := os.MkdirAll(subDir, 0o700); err != nil {
		t.Fatal(err)
	}
	symDir := filepath.Join(dir, "dirlink")
	if err := os.Symlink(subDir, symDir); err != nil {
		t.Fatal(err)
	}
	upperTmp := writeFile("upper_case", 10) + ".TMP"
	if err := os.WriteFile(upperTmp, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name string
		path string
		sent error
	}{
		{"symlink_file", symFile, ErrInvalidRawUpload},
		{"symlink_dir", symDir, ErrInvalidRawUpload},
		{"directory", subDir, ErrInvalidRawUpload},
		{"char_device", "/dev/null", ErrInvalidRawUpload},
		{"zero_byte", writeFile("empty.txt", 0), ErrInvalidRawUpload},
		{"dot_file", writeFile(".custom_state.json", 10), ErrInvalidRawUpload},
		{"dot_hprof", writeFile(".leak.hprof", 10), ErrInvalidRawUpload},
		{"tmp_suffix", writeFile("leak.hprof.tmp", 10), ErrInvalidRawUpload},
		{"part_suffix", writeFile("snap.part", 10), ErrInvalidRawUpload},
		{"new_suffix", writeFile("curve.new", 10), ErrInvalidRawUpload},
		{"upper_tmp_suffix", upperTmp, ErrInvalidRawUpload},
		{"over_max_upload_bytes", writeFile("big.hprof", 1025), ErrObjectTooLarge},
		{"missing_file", filepath.Join(dir, "missing.txt"), os.ErrNotExist},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pBefore, _, cBefore := m.counts()
			_, err := c.UploadFileRaw(context.Background(), tc.path, UploadMetadata{
				Role:      RoleCustomArtifact,
				ObjectKey: "custom-artifacts/1/jobs/1/steps/k_12345678/out.txt",
			})
			if err == nil {
				t.Fatalf("expected rejection for %s (%s)", tc.name, tc.path)
			}
			if tc.sent != nil && !errors.Is(err, tc.sent) {
				t.Fatalf("err = %v, want errors.Is %v", err, tc.sent)
			}
			pAfter, _, cAfter := m.counts()
			if pAfter != pBefore || cAfter != cBefore {
				t.Fatalf("rejected upload reached control plane: presign %d->%d complete %d->%d", pBefore, pAfter, cBefore, cAfter)
			}
		})
	}
}

func TestUploadFileRawByteMismatchGrantCapAndVerifiedGate(t *testing.T) {
	ctx := context.Background()
	planRunID := int64(9)
	meta := UploadMetadata{
		Role:      RoleCustomArtifact,
		ObjectKey: "custom-artifacts/9/jobs/3/steps/s_12345678/data.txt",
		PlanRunID: &planRunID,
	}

	t.Run("transport_reads_fewer_bytes_than_declared", func(t *testing.T) {
		m, srv := newRawUploadMock(t)
		dir := t.TempDir()
		p := filepath.Join(dir, "data.txt")
		if err := os.WriteFile(p, bytes.Repeat([]byte("x"), 500), 0o600); err != nil {
			t.Fatal(err)
		}
		rt := rawRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			buf := make([]byte, 16)
			_, _ = req.Body.Read(buf) // read only 16 bytes and pretend PUT succeeded
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     http.Header{"ETag": []string{"\"short\""}},
				Body:       io.NopCloser(bytes.NewReader(nil)),
				Request:    req,
			}, nil
		})
		c, err := NewClient(Config{
			ControlPlaneBaseURL: srv.URL,
			AgentSecret:         "raw-test-secret",
			StorageClient:       &http.Client{Transport: rt},
		})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.UploadFileRaw(ctx, p, meta)
		if !errors.Is(err, ErrUploadSizeMismatch) {
			t.Fatalf("err = %v, want ErrUploadSizeMismatch", err)
		}
		if _, _, cCount := m.counts(); cCount != 0 {
			t.Fatalf("CompleteUpload must NOT run on byte mismatch, ran %d times", cCount)
		}
	})

	t.Run("file_truncated_while_putting", func(t *testing.T) {
		m, srv := newRawUploadMock(t)
		dir := t.TempDir()
		p := filepath.Join(dir, "data.txt")
		if err := os.WriteFile(p, bytes.Repeat([]byte("y"), 400), 0o600); err != nil {
			t.Fatal(err)
		}
		rt := rawRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			if err := os.Truncate(p, 20); err != nil {
				return nil, err
			}
			_, _ = io.Copy(io.Discard, req.Body)
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(nil)),
				Request:    req,
			}, nil
		})
		c, err := NewClient(Config{
			ControlPlaneBaseURL: srv.URL,
			AgentSecret:         "raw-test-secret",
			StorageClient:       &http.Client{Transport: rt},
		})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.UploadFileRaw(ctx, p, meta)
		if !errors.Is(err, ErrUploadSizeMismatch) {
			t.Fatalf("err = %v, want ErrUploadSizeMismatch on truncated file", err)
		}
		if _, _, cCount := m.counts(); cCount != 0 {
			t.Fatalf("CompleteUpload must NOT run on truncated PUT, ran %d", cCount)
		}
	})

	t.Run("file_grown_during_put_rejected_by_probe", func(t *testing.T) {
		m, srv := newRawUploadMock(t)
		dir := t.TempDir()
		p := filepath.Join(dir, "data.txt")
		if err := os.WriteFile(p, []byte("0123456789abcdef"), 0o600); err != nil {
			t.Fatal(err)
		}
		rt := rawRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			_, _ = io.Copy(io.Discard, req.Body)
			af, _ := os.OpenFile(p, os.O_APPEND|os.O_WRONLY, 0o600)
			_, _ = af.Write([]byte("MORE"))
			_ = af.Close()
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(nil)),
				Request:    req,
			}, nil
		})
		c, err := NewClient(Config{
			ControlPlaneBaseURL: srv.URL,
			AgentSecret:         "raw-test-secret",
			StorageClient:       &http.Client{Transport: rt},
		})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.UploadFileRaw(ctx, p, meta)
		if !errors.Is(err, ErrUploadSizeMismatch) {
			t.Fatalf("err = %v, want ErrUploadSizeMismatch on grown file", err)
		}
		if _, _, cCount := m.counts(); cCount != 0 {
			t.Fatalf("CompleteUpload must NOT run on grown file, ran %d", cCount)
		}
	})

	t.Run("grant_max_bytes_enforced", func(t *testing.T) {
		m, srv := newRawUploadMock(t)
		m.grantMaxBytes = 64
		dir := t.TempDir()
		p := filepath.Join(dir, "data.txt")
		if err := os.WriteFile(p, bytes.Repeat([]byte("z"), 100), 0o600); err != nil {
			t.Fatal(err)
		}
		c, err := NewClient(Config{ControlPlaneBaseURL: srv.URL, AgentSecret: "raw-test-secret"})
		if err != nil {
			t.Fatal(err)
		}
		_, err = c.UploadFileRaw(ctx, p, meta)
		if !errors.Is(err, ErrObjectTooLarge) {
			t.Fatalf("err = %v, want ErrObjectTooLarge", err)
		}
		if _, putC, cCount := m.counts(); putC != 0 || cCount != 0 {
			t.Fatalf("oversize vs grant must not PUT or Complete: put=%d complete=%d", putC, cCount)
		}
	})

	t.Run("complete_verified_false_returns_error_and_unverified", func(t *testing.T) {
		m, srv := newRawUploadMock(t)
		m.verified = false
		dir := t.TempDir()
		p := filepath.Join(dir, "data.txt")
		content := []byte("heap-profile-payload")
		if err := os.WriteFile(p, content, 0o600); err != nil {
			t.Fatal(err)
		}
		c, err := NewClient(Config{ControlPlaneBaseURL: srv.URL, AgentSecret: "raw-test-secret"})
		if err != nil {
			t.Fatal(err)
		}
		res, err := c.UploadFileRaw(ctx, p, meta)
		if !errors.Is(err, ErrUploadNotVerified) || res.Completion.Verified {
			t.Fatalf("verified=false must yield ErrUploadNotVerified, got res=%+v err=%v", res.Completion, err)
		}
		m.mu.Lock()
		m.verified = true
		m.mu.Unlock()
		res2, err := c.UploadFileRaw(ctx, p, meta)
		if err != nil || !res2.Completion.Verified {
			t.Fatalf("idempotent retry with same key failed: %+v err=%v", res2, err)
		}
	})
}
