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
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/klauspost/compress/zstd"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go/jetstream"
	"golang.org/x/sys/unix"
)

func buildTarZstd(t *testing.T, entries []struct {
	Name     string
	Body     []byte
	Typeflag byte
	Linkname string
}) ([]byte, string) {
	t.Helper()
	var buf bytes.Buffer
	zw, err := zstd.NewWriter(&buf)
	if err != nil {
		t.Fatalf("zstd writer: %v", err)
	}
	tw := tar.NewWriter(zw)
	for _, e := range entries {
		tf := e.Typeflag
		if tf == 0 {
			tf = tar.TypeReg
		}
		hdr := &tar.Header{
			Name:     e.Name,
			Mode:     0o644,
			Size:     int64(len(e.Body)),
			Typeflag: tf,
			Linkname: e.Linkname,
			ModTime:  time.Date(2026, 12, 19, 8, 0, 0, 0, time.UTC),
		}
		if tf == tar.TypeDir {
			hdr.Mode = 0o755
			hdr.Size = 0
		}
		if err := tw.WriteHeader(hdr); err != nil {
			t.Fatalf("tar header %s: %v", e.Name, err)
		}
		if len(e.Body) > 0 && (tf == tar.TypeReg || tf == tar.TypeRegA) {
			if _, err := tw.Write(e.Body); err != nil {
				t.Fatalf("tar write %s: %v", e.Name, err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatalf("tar close: %v", err)
	}
	if err := zw.Close(); err != nil {
		t.Fatalf("zstd close: %v", err)
	}
	raw := buf.Bytes()
	sum := sha256.Sum256(raw)
	return raw, hex.EncodeToString(sum[:])
}

func TestValidatorsDefenseInDepth(t *testing.T) {
	badFolders := []string{
		"", "  ", " leading", "trailing ", "../escape", "a/b", `a\b`,
		"bad\x00name", "proj_10.1.2.3_run", "proj_172-21-8-31_run",
		"run_192.168.1.5", "run_192-168-1-5", ".hidden",
	}
	for _, bad := range badFolders {
		if _, err := ValidateTargetFolderName(bad); err == nil {
			t.Errorf("expected ValidateTargetFolderName(%q) to fail", bad)
		}
	}
	if got, err := ValidateTargetFolderName("Monkey_V150_20261219"); err != nil || got != "Monkey_V150_20261219" {
		t.Fatalf("valid folder rejected: got=%q err=%v", got, err)
	}
	if _, err := ValidateMergeStrategy("overwrite"); err == nil {
		t.Fatalf("expected invalid merge_strategy rejected")
	}
	if _, err := ValidateVendorPathPrefix("relative/path"); err == nil {
		t.Fatalf("expected relative vendor prefix rejected")
	}
	if _, err := ValidateVendorPathPrefix("/home/../etc"); err == nil {
		t.Fatalf("expected traversal vendor prefix rejected")
	}
	if got, err := ValidateVendorPathPrefix("/home/jxtinno/"); err != nil || got != "/home/jxtinno" {
		t.Fatalf("valid vendor prefix failed: got=%q err=%v", got, err)
	}
}

func TestDownloadAndExtractSecurityGuards(t *testing.T) {
	tmp := t.TempDir()
	goodArchive, goodSHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "ZZ_INTERNAL", Body: []byte("ok")},
	})

	var sawHost string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sawHost = r.Host
		_, _ = w.Write(goodArchive)
	}))
	defer srv.Close()

	// Loopback S3 dial override must preserve SigV4 Host header from presigned URL.
	dialAddr := strings.TrimPrefix(srv.URL, "http://")
	client := NewLoopbackHTTPClient(dialAddr, 10*time.Second)
	presignedURL := "http://storage-sigv4.example:9000/stp-evidence/runs/1/a.tar.zst?X-Amz-Signature=deadbeef"
	dstArchive := filepath.Join(tmp, "good.tar.zst")
	if err := DownloadAndVerifyArchive(context.Background(), client, presignedURL, dstArchive, goodSHA, int64(len(goodArchive)), DefaultMaxArchiveBytes); err != nil {
		t.Fatalf("loopback download failed: %v", err)
	}
	if sawHost != "storage-sigv4.example:9000" {
		t.Fatalf("SigV4 Host header was not preserved: got %q", sawHost)
	}

	// Wrong SHA256 must fail closed with ErrDigestMismatch.
	badSHA := strings.Repeat("0", 64)
	if err := DownloadAndVerifyArchive(context.Background(), client, presignedURL, filepath.Join(tmp, "badsha.tar.zst"), badSHA, int64(len(goodArchive)), DefaultMaxArchiveBytes); !errors.Is(err, ErrDigestMismatch) {
		t.Fatalf("expected ErrDigestMismatch on wrong sha256, got: %v", err)
	}

	// Wrong size must fail closed with ErrDigestMismatch.
	if err := DownloadAndVerifyArchive(context.Background(), client, presignedURL, filepath.Join(tmp, "badsize.tar.zst"), goodSHA, int64(len(goodArchive))+10, DefaultMaxArchiveBytes); !errors.Is(err, ErrDigestMismatch) {
		t.Fatalf("expected ErrDigestMismatch on wrong size, got: %v", err)
	}

	// Hostile archives: traversal, absolute path, symlink, hardlink must all be rejected.
	hostileCases := []struct {
		name  string
		entry struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}
	}{
		{"traversal", struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{Name: "../escape.txt", Body: []byte("boom")}},
		{"mid_traversal", struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{Name: "a/b/../escape.txt", Body: []byte("boom")}},
		{"absolute", struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{Name: "/etc/passwd", Body: []byte("boom")}},
		{"symlink", struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{Name: "link", Typeflag: tar.TypeSymlink, Linkname: "/etc/passwd"}},
		{"hardlink", struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{Name: "hlink", Typeflag: tar.TypeLink, Linkname: "ZZ_INTERNAL"}},
	}
	for _, tc := range hostileCases {
		raw, _ := buildTarZstd(t, []struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{tc.entry})
		p := filepath.Join(tmp, tc.name+".tar.zst")
		if err := os.WriteFile(p, raw, 0o600); err != nil {
			t.Fatal(err)
		}
		_, err := ExtractTarZstdSafe(context.Background(), p, filepath.Join(tmp, "out_"+tc.name), ExtractLimits{})
		if !errors.Is(err, ErrUnsafeArchiveEntry) {
			t.Errorf("hostile case %s: expected ErrUnsafeArchiveEntry, got %v", tc.name, err)
		}
	}

	// Zip-bomb budget exceeded must fail closed with ErrArchiveLimitExceeded.
	bigBody := bytes.Repeat([]byte("A"), 4096)
	bigRaw, _ := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{{Name: "huge.bin", Body: bigBody}})
	bigPath := filepath.Join(tmp, "big.tar.zst")
	if err := os.WriteFile(bigPath, bigRaw, 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := ExtractTarZstdSafe(context.Background(), bigPath, filepath.Join(tmp, "out_big"), ExtractLimits{
		MaxExtractedBytes:  1024,
		MaxSingleFileBytes: 1024,
	})
	if !errors.Is(err, ErrArchiveLimitExceeded) {
		t.Fatalf("expected ErrArchiveLimitExceeded, got %v", err)
	}

	// R1: Pre-existing symlink inside extraction dir must be rejected via os.OpenRoot + O_NOFOLLOW.
	symDst := filepath.Join(tmp, "out_symlink_target")
	if err := os.MkdirAll(symDst, 0o755); err != nil {
		t.Fatal(err)
	}
	outsideFile := filepath.Join(tmp, "outside_secret.txt")
	if err := os.WriteFile(outsideFile, []byte("keep-intact"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideFile, filepath.Join(symDst, "ZZ_INTERNAL")); err != nil {
		t.Fatal(err)
	}
	if _, err := ExtractTarZstdSafe(context.Background(), dstArchive, symDst, ExtractLimits{}); !errors.Is(err, ErrSymlinkRejected) {
		t.Fatalf("expected ErrSymlinkRejected on pre-existing symlink target, got %v", err)
	}
	afterOutside, _ := os.ReadFile(outsideFile)
	if string(afterOutside) != "keep-intact" {
		t.Fatalf("outside file was modified through symlink: %q", string(afterOutside))
	}
}

func TestRunnerDualPlatformMultiBuildIsolationAndOverwriteGuards(t *testing.T) {
	exportRoot := filepath.Join(t.TempDir(), "smb_export")
	manifestSHA := strings.Repeat("b", 64)

	// Build 3 archives:
	// 1) MTK V150 with pre-extracted *.DEC/__exp_main.txt
	mtk150Tar, mtk150SHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "ZZ_INTERNAL", Body: []byte("JE,1,2")},
		{Name: "db.01.JE.dbg.DEC/__exp_main.txt", Body: []byte("Exception Class: Java")},
	})
	// 2) MTK V151 with only .dbg (exercises optional transitional DecExtractHook)
	mtk151Tar, mtk151SHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "ZZ_INTERNAL", Body: []byte("ANR,3,4")},
		{Name: "db.02.ANR.dbg", Body: []byte("raw-dbg-payload")},
	})
	// 3) UNISOC P532AA-V56 (no .DEC, must NEVER invoke DecExtractHook)
	unisocTar, unisocSHA := buildTarZstd(t, []struct {
		Name     string
		Body     []byte
		Typeflag byte
		Linkname string
	}{
		{Name: "unievent_info", Body: []byte("ANR com.demo.c")},
	})

	s3Objects := map[string][]byte{
		"/mtk150.tar.zst": mtk150Tar,
		"/mtk151.tar.zst": mtk151Tar,
		"/unisoc.tar.zst": unisocTar,
	}
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, ok := s3Objects[r.URL.Path]
		if !ok {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(raw)
	}))
	defer s3Srv.Close()

	var mu sync.Mutex
	mergeStrategy := "create_new"
	attempt := 0
	var lastComplete CompleteRequest
	var renderedPaths []string

	cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-STP-Exporter-Token") != "secret-token" {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"detail":{"code":"delivery_exporter_unauthorized","message":"bad token"}}`))
			return
		}
		mu.Lock()
		defer mu.Unlock()
		parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
		reqExportID := "exp_20261219_aabbccdd"
		if len(parts) >= 5 {
			reqExportID = parts[4]
		}
		switch {
		case strings.HasSuffix(r.URL.Path, "/claim"):
			attempt++
			resp := map[string]any{
				"data": ClaimResponse{
					ExportID:         reqExportID,
					PackageID:        "dlv_20261219_11223344",
					RootPlanRunID:    1001,
					ManifestSHA256:   manifestSHA,
					TargetFolderName: "P532_Monkey_R1",
					MergeStrategy:    mergeStrategy,
					VendorPathPrefix: "/home/jxtinno",
					Attempt:          attempt,
					Slices: []ClaimSlice{
						{
							SliceKey:     "mtk__V150_11111111",
							Platform:     "mtk",
							BuildVersion: "MLD-V150",
							BuildSlug:    "V150_11111111",
							SliceDirName: "mtk_V150_11111111",
							IssueCount:   1,
							Representatives: []ClaimRepresentative{{
								IssueIndex:      1,
								OccurrenceKey:   "occ-mtk-150",
								Serial:          "SER001",
								Entry:           "db.01.JE",
								ObjectKey:       "runs/1001/mtk150.tar.zst",
								SHA256:          mtk150SHA,
								SizeBytes:       int64(len(mtk150Tar)),
								PresignedGetURL: s3Srv.URL + "/mtk150.tar.zst",
							}},
						},
						{
							SliceKey:     "mtk__V151_22222222",
							Platform:     "mtk",
							BuildVersion: "MLD-V151",
							BuildSlug:    "V151_22222222",
							SliceDirName: "mtk_V151_22222222",
							IssueCount:   1,
							Representatives: []ClaimRepresentative{{
								IssueIndex:      1,
								OccurrenceKey:   "occ-mtk-151",
								Serial:          "SER001",
								Entry:           "db.02.ANR",
								ObjectKey:       "runs/1001/mtk151.tar.zst",
								SHA256:          mtk151SHA,
								SizeBytes:       int64(len(mtk151Tar)),
								PresignedGetURL: s3Srv.URL + "/mtk151.tar.zst",
							}},
						},
						{
							SliceKey:     "unisoc__V56_33333333",
							Platform:     "unisoc",
							BuildVersion: "P532AA-V56",
							BuildSlug:    "V56_33333333",
							SliceDirName: "unisoc_V56_33333333",
							IssueCount:   1,
							Representatives: []ClaimRepresentative{{
								IssueIndex:      1,
								OccurrenceKey:   "occ-uni-56",
								Serial:          "SER002",
								Entry:           "ANR.4001",
								ObjectKey:       "runs/1001/unisoc.tar.zst",
								SHA256:          unisocSHA,
								SizeBytes:       int64(len(unisocTar)),
								PresignedGetURL: s3Srv.URL + "/unisoc.tar.zst",
							}},
						},
					},
				},
				"error": nil,
			}
			_ = json.NewEncoder(w).Encode(resp)

		case strings.HasSuffix(r.URL.Path, "/render-final-xls"):
			var req RenderFinalXlsRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			renderedPaths = nil
			var outSlices []RenderedFinalXlsSlice
			for _, sl := range req.Slices {
				for _, rp := range sl.ResolvedPaths {
					renderedPaths = append(renderedPaths, rp.VendorPath)
				}
				xlsBytes := []byte("FAKE-XLS-CONTENT:" + sl.SliceKey)
				sum := sha256.Sum256(xlsBytes)
				prefix := "Result_None_None_MonkeyAEE_SH_"
				if strings.HasPrefix(sl.SliceKey, "unisoc__") {
					prefix = "Result_None_None_MonkeyAEE_SPRD_"
				}
				outSlices = append(outSlices, RenderedFinalXlsSlice{
					SliceKey:     sl.SliceKey,
					SliceDirName: strings.Replace(sl.SliceKey, "__", "_", 1),
					Filename:     prefix + "20261219_160000.xls",
					SHA256:       hex.EncodeToString(sum[:]),
					SizeBytes:    int64(len(xlsBytes)),
					ContentB64:   base64.StdEncoding.EncodeToString(xlsBytes),
				})
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": RenderFinalXlsResponse{
					ExportID:       reqExportID,
					PackageID:      "dlv_20261219_11223344",
					ManifestSHA256: manifestSHA,
					Attempt:        req.Attempt,
					TSCompact:      "20261219_160000",
					Slices:         outSlices,
				},
				"error": nil,
			})

		case strings.HasSuffix(r.URL.Path, "/complete"):
			body, _ := io.ReadAll(r.Body)
			_ = json.Unmarshal(body, &lastComplete)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data":  ExportStatusOut{ExportID: reqExportID, Status: lastComplete.Status, Attempt: lastComplete.Attempt},
				"error": nil,
			})
		}
	}))
	defer cpSrv.Close()

	var decHookCalls atomic.Int32
	runner, err := NewRunner(RunnerConfig{
		HostID:     "storage-831",
		ExportRoot: exportRoot,
		DecLockDir: filepath.Join(t.TempDir(), "lock"),
		DecExtractHook: func(ctx context.Context, dbgPath, workDir string) (string, error) {
			decHookCalls.Add(1)
			decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
			if err := os.MkdirAll(decDir, 0o755); err != nil {
				return "", err
			}
			if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("extracted ANR"), 0o644); err != nil {
				return "", err
			}
			return decDir, nil
		},
	}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
	if err != nil {
		t.Fatalf("NewRunner: %v", err)
	}

	// 1. First create_new run succeeds with all 3 isolated slice dirs & exact vendor paths.
	res, err := runner.Execute(context.Background(), "exp_20261219_aabbccdd")
	if err != nil {
		t.Fatalf("first Execute failed: %v", err)
	}
	if res.Receipt == nil || len(res.Receipt.Slices) != 3 {
		t.Fatalf("expected 3 slices in receipt, got %+v", res.Receipt)
	}
	if decHookCalls.Load() != 1 {
		t.Fatalf("expected DecExtractHook called exactly once (for MTK V151 only, never UNISOC), got %d", decHookCalls.Load())
	}
	if lastComplete.Status != "SUCCEEDED" {
		t.Fatalf("expected CP complete SUCCEEDED, got %q", lastComplete.Status)
	}

	// Verify 3 isolated slice directories & final .xls + export_receipt.json exist without colliding.
	for _, wantDir := range []string{
		filepath.Join(exportRoot, "P532_Monkey_R1", "mtk_V150_11111111"),
		filepath.Join(exportRoot, "P532_Monkey_R1", "mtk_V151_22222222"),
		filepath.Join(exportRoot, "P532_Monkey_R1", "unisoc_V56_33333333"),
	} {
		if _, err := os.Stat(filepath.Join(wantDir, "export_receipt.json")); err != nil {
			t.Errorf("missing export_receipt.json in %s: %v", wantDir, err)
		}
	}
	wantVendorPaths := map[string]bool{
		"/home/jxtinno/P532_Monkey_R1/mtk_V150_11111111/SER001/aee_exp/db.01.JE/db.01.JE.dbg.DEC/__exp_main.txt": true,
		"/home/jxtinno/P532_Monkey_R1/mtk_V151_22222222/SER001/aee_exp/db.02.ANR/db.02.ANR.dbg.DEC/__exp_main.txt": true,
		"/home/jxtinno/P532_Monkey_R1/unisoc_V56_33333333/SER002/ANR.4001/": true,
	}
	for _, vp := range renderedPaths {
		if !wantVendorPaths[vp] {
			t.Errorf("unexpected vendor path: %q", vp)
		}
	}

	// 2. A DIFFERENT export_id with create_new targeting an existing folder must fail closed with ErrTargetConflict and report FAILED.
	if _, err := runner.Execute(context.Background(), "exp_20261219_second00"); !errors.Is(err, ErrTargetConflict) {
		t.Fatalf("expected ErrTargetConflict on second create_new, got %v", err)
	}
	if lastComplete.Status != "FAILED" || lastComplete.ErrorCode != "delivery_target_conflict" {
		t.Fatalf("expected FAILED/delivery_target_conflict reported to CP, got %+v", lastComplete)
	}

	// 3. Re-running with merge_existing skips identical dirs and backs up existing Result_*.xls.
	mu.Lock()
	mergeStrategy = "merge_existing"
	mu.Unlock()
	res2, err := runner.Execute(context.Background(), "exp_20261219_aabbccdd")
	if err != nil {
		t.Fatalf("merge_existing Execute failed: %v", err)
	}
	for _, sl := range res2.Receipt.Slices {
		if sl.Representatives[0].Action != "skipped" {
			t.Errorf("slice %s expected skipped on identical content, got %q", sl.SliceKey, sl.Representatives[0].Action)
		}
		if len(sl.Backups) != 1 || !strings.Contains(sl.Backups[0].Backup, ".bak-") {
			t.Errorf("slice %s expected 1 .bak backup, got %+v", sl.SliceKey, sl.Backups)
		}
	}

	// 4. Tampering an existing non-.DEC file in destination must fail closed (ErrOverwriteRejected).
	tamperFile := filepath.Join(exportRoot, "P532_Monkey_R1", "unisoc_V56_33333333", "SER002", "ANR.4001", "unievent_info")
	if err := os.WriteFile(tamperFile, []byte("DIVERGENT-CONTENT"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := runner.Execute(context.Background(), "exp_20261219_aabbccdd"); !errors.Is(err, ErrOverwriteRejected) {
		t.Fatalf("expected ErrOverwriteRejected on divergent destination, got %v", err)
	}
	if lastComplete.Status != "FAILED" || lastComplete.ErrorCode != "delivery_export_overwrite_rejected" {
		t.Fatalf("expected FAILED/delivery_export_overwrite_rejected, got %+v", lastComplete)
	}
}

type stubExecutor struct {
	mu      sync.Mutex
	handled []string
	doneCh  chan string
}

func (s *stubExecutor) Execute(ctx context.Context, exportID string) (*ExecuteResult, error) {
	s.mu.Lock()
	s.handled = append(s.handled, exportID)
	s.mu.Unlock()
	if s.doneCh != nil {
		s.doneCh <- exportID
	}
	return &ExecuteResult{}, nil
}

func startEmbeddedNATS(t *testing.T, port int, storeDir string) *natsserver.Server {
	t.Helper()
	opts := &natsserver.Options{
		Host:      "127.0.0.1",
		Port:      port,
		JetStream: true,
		StoreDir:  storeDir,
		NoSigs:    true,
	}
	s, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatalf("new nats server: %v", err)
	}
	go s.Start()
	if !s.ReadyForConnections(5 * time.Second) {
		t.Fatalf("nats server did not become ready")
	}
	return s
}

func TestDaemonConsumeSurvivesBrokerRestartAndTermsPoison(t *testing.T) {
	storeDir := t.TempDir()
	srv := startEmbeddedNATS(t, -1, storeDir)
	port := srv.Addr().(*net.TCPAddr).Port
	defer func() {
		if srv != nil {
			srv.Shutdown()
		}
	}()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := natsclient.Connect(ctx, natsclient.Config{
		URL:           srv.ClientURL(),
		HostID:        "exporter-test",
		ReconnectWait: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("connect nats: %v", err)
	}
	defer client.Close()

	_, err = client.JetStream().CreateStream(ctx, jetstream.StreamConfig{
		Name:     natsclient.StreamJobs,
		Subjects: []string{"stp.jobs.>"},
	})
	if err != nil {
		t.Fatalf("create STP_JOBS stream: %v", err)
	}

	exec := &stubExecutor{doneCh: make(chan string, 4)}
	loopDone := make(chan error, 1)
	go func() {
		loopDone <- ConsumeExportJobs(ctx, client, exec, DaemonConfig{
			FetchMaxWait:       200 * time.Millisecond,
			AckWait:            5 * time.Second,
			InProgressInterval: 1 * time.Second,
		})
	}()

	// 1. Poison JSON must be termed cleanly without blocking subsequent valid jobs.
	if _, err := client.JetStream().Publish(ctx, DefaultExportSubject, []byte("{bad-json")); err != nil {
		t.Fatal(err)
	}
	// 2. First valid job.
	msg1, _ := json.Marshal(DispatchMessage{
		Schema:        ExportDispatchSchema,
		SchemaVersion: ExportDispatchSchemaVersion,
		ExportID:      "exp_before_restart",
	})
	if _, err := client.JetStream().Publish(ctx, DefaultExportSubject, msg1); err != nil {
		t.Fatal(err)
	}
	select {
	case id := <-exec.doneCh:
		if id != "exp_before_restart" {
			t.Fatalf("unexpected first export id: %q", id)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for first export job")
	}

	// Wait for JetStream to record both the poison Term and msg1 DoubleAck before broker shutdown.
	ackDeadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(ackDeadline) {
		if c, err := client.JetStream().Consumer(ctx, natsclient.StreamJobs, DefaultDurableConsumer); err == nil {
			if info, err := c.Info(ctx); err == nil && info.NumAckPending == 0 && info.NumPending == 0 {
				break
			}
		}
		time.Sleep(20 * time.Millisecond)
	}

	// 3. Restart broker on same port + storeDir and verify consumer auto-rebinds and delivers msg2.
	srv.Shutdown()
	srv.WaitForShutdown()
	srv = startEmbeddedNATS(t, port, storeDir)

	deadline := time.Now().Add(5 * time.Second)
	for !client.IsConnected() && time.Now().Before(deadline) {
		time.Sleep(25 * time.Millisecond)
	}
	if !client.IsConnected() {
		t.Fatal("nats client did not reconnect after broker restart")
	}

	msg2, _ := json.Marshal(DispatchMessage{
		Schema:        ExportDispatchSchema,
		SchemaVersion: ExportDispatchSchemaVersion,
		ExportID:      "exp_after_restart",
	})
	if _, err := client.JetStream().Publish(ctx, DefaultExportSubject, msg2); err != nil {
		t.Fatal(err)
	}
	select {
	case id := <-exec.doneCh:
		if id != "exp_after_restart" {
			t.Fatalf("unexpected second export id: %q", id)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for second export job after broker restart")
	}

	// 4. Permanent client.Close() must cause ConsumeExportJobs to exit promptly.
	client.Close()
	select {
	case err := <-loopDone:
		if err != nil {
			t.Fatalf("ConsumeExportJobs returned error on close: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("ConsumeExportJobs did not exit promptly after client.Close()")
	}
}

func TestR2TransientRetryAndCreateNewResumeAndN4Flock(t *testing.T) {
	// R2-A: Transport error (connection refused on CP) MUST NakWithDelay, never Ack-drop.
	t.Run("R2A_TransportErrorNAKsInsteadOfAckDrop", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		closedAddr := ln.Addr().String()
		_ = ln.Close()

		storeDir := t.TempDir()
		srv := startEmbeddedNATS(t, -1, storeDir)
		defer srv.Shutdown()

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		client, err := natsclient.Connect(ctx, natsclient.Config{
			URL:    srv.ClientURL(),
			HostID: "exporter-r2a",
		})
		if err != nil {
			t.Fatal(err)
		}
		defer client.Close()

		if _, err := client.JetStream().CreateStream(ctx, jetstream.StreamConfig{
			Name:     natsclient.StreamJobs,
			Subjects: []string{"stp.jobs.>"},
		}); err != nil {
			t.Fatal(err)
		}

		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: filepath.Join(t.TempDir(), "export"),
		}, NewControlPlaneClient("http://"+closedAddr, "secret", &http.Client{Timeout: 500 * time.Millisecond}), nil)
		if err != nil {
			t.Fatal(err)
		}

		loopDone := make(chan error, 1)
		go func() {
			loopDone <- ConsumeExportJobs(ctx, client, runner, DaemonConfig{
				FetchMaxWait: 100 * time.Millisecond,
				AckWait:      5 * time.Second,
				NakDelay:     80 * time.Millisecond,
			})
		}()

		payload, _ := json.Marshal(DispatchMessage{
			Schema:        ExportDispatchSchema,
			SchemaVersion: ExportDispatchSchemaVersion,
			ExportID:      "exp_r2a_connrefused",
		})
		if _, err := client.JetStream().Publish(ctx, DefaultExportSubject, payload); err != nil {
			t.Fatal(err)
		}

		// Wait until JetStream has redelivered at least twice (proving NakWithDelay, NOT Ack!).
		deadline := time.Now().Add(4 * time.Second)
		redelivered := false
		for time.Now().Before(deadline) {
			if c, err := client.JetStream().Consumer(ctx, natsclient.StreamJobs, DefaultDurableConsumer); err == nil {
				if info, err := c.Info(ctx); err == nil {
					if info.NumRedelivered >= 1 && (info.NumPending+uint64(info.NumAckPending) > 0 || info.Delivered.Consumer >= 2) {
						redelivered = true
						break
					}
				}
			}
			time.Sleep(30 * time.Millisecond)
		}
		if !redelivered {
			t.Fatal("expected JetStream consumer to NAK and redeliver on connection refused, but message appears Ack-dropped")
		}
		cancel()
		select {
		case <-loopDone:
		case <-time.After(3 * time.Second):
			t.Fatal("consumer loop did not exit on cancel")
		}
	})

	// R2-B + R2-C: Transient render-final-xls 503, SIGTERM cancel, and CompleteExport 503 create_new idempotent resume.
	t.Run("R2B_And_R2C_Transient503CancelAndCreateNewResume", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		manifestSHA := strings.Repeat("c", 64)
		uniTar, uniSHA := buildTarZstd(t, []struct {
			Name     string
			Body     []byte
			Typeflag byte
			Linkname string
		}{
			{Name: "unievent_info", Body: []byte("ANR com.demo.retry")},
		})

		s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = w.Write(uniTar)
		}))
		defer s3Srv.Close()

		var mu sync.Mutex
		attempt := 0
		render503 := true
		cancelOnRender := false
		var renderCancelFn context.CancelFunc
		complete503Once := false
		var completeCalls []CompleteRequest

		cpSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			mu.Lock()
			defer mu.Unlock()
			parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
			reqExportID := parts[4]
			switch {
			case strings.HasSuffix(r.URL.Path, "/claim"):
				attempt++
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data": ClaimResponse{
						ExportID:         reqExportID,
						PackageID:        "dlv_20261219_r2bc",
						RootPlanRunID:    2001,
						ManifestSHA256:   manifestSHA,
						TargetFolderName: "R2_Retry_Folder",
						MergeStrategy:    "create_new",
						VendorPathPrefix: "/home/jxtinno",
						Attempt:          attempt,
						Slices: []ClaimSlice{{
							SliceKey:     "unisoc__V99_aaaaaaaa",
							Platform:     "unisoc",
							BuildVersion: "P532-V99",
							BuildSlug:    "V99_aaaaaaaa",
							SliceDirName: "unisoc_V99_aaaaaaaa",
							IssueCount:   1,
							Representatives: []ClaimRepresentative{{
								IssueIndex:      1,
								OccurrenceKey:   "occ-uni-r2",
								Serial:          "SER_R2",
								Entry:           "ANR.9001",
								ObjectKey:       "runs/2001/uni.tar.zst",
								SHA256:          uniSHA,
								SizeBytes:       int64(len(uniTar)),
								PresignedGetURL: s3Srv.URL + "/uni.tar.zst",
							}},
						}},
					},
					"error": nil,
				})
			case strings.HasSuffix(r.URL.Path, "/render-final-xls"):
				if cancelOnRender && renderCancelFn != nil {
					renderCancelFn()
				}
				if render503 {
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(`{"detail":{"code":"service_unavailable","message":"cp restarting"}}`))
					return
				}
				var req RenderFinalXlsRequest
				_ = json.NewDecoder(r.Body).Decode(&req)
				xlsBytes := []byte("FINAL-XLS-R2C")
				sum := sha256.Sum256(xlsBytes)
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data": RenderFinalXlsResponse{
						ExportID:       reqExportID,
						PackageID:      "dlv_20261219_r2bc",
						ManifestSHA256: manifestSHA,
						Attempt:        req.Attempt,
						TSCompact:      "20261219_170000",
						Slices: []RenderedFinalXlsSlice{{
							SliceKey:     "unisoc__V99_aaaaaaaa",
							SliceDirName: "unisoc_V99_aaaaaaaa",
							Filename:     "Result_None_None_MonkeyAEE_SPRD_V99_20261219_170000.xls",
							SHA256:       hex.EncodeToString(sum[:]),
							SizeBytes:    int64(len(xlsBytes)),
							ContentB64:   base64.StdEncoding.EncodeToString(xlsBytes),
						}},
					},
					"error": nil,
				})
			case strings.HasSuffix(r.URL.Path, "/complete"):
				var req CompleteRequest
				_ = json.NewDecoder(r.Body).Decode(&req)
				completeCalls = append(completeCalls, req)
				if complete503Once {
					complete503Once = false
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = w.Write([]byte(`{"detail":{"code":"service_unavailable","message":"cp restart on complete"}}`))
					return
				}
				_ = json.NewEncoder(w).Encode(map[string]any{
					"data":  ExportStatusOut{ExportID: reqExportID, Status: req.Status, Attempt: req.Attempt},
					"error": nil,
				})
			}
		}))
		defer cpSrv.Close()

		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
		}, NewControlPlaneClient(cpSrv.URL, "secret", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatal(err)
		}

		// R2-B (1): render-final-xls returns 503 -> MUST NOT call /complete(FAILED); must clean up targetDir!
		_, err = runner.Execute(context.Background(), "exp_r2_same_id")
		if err == nil || !IsRetryableError(context.Background(), err) {
			t.Fatalf("expected retryable 503 error, got: %v", err)
		}
		mu.Lock()
		if len(completeCalls) != 0 {
			t.Fatalf("expected zero /complete calls on transient render 503, got %+v", completeCalls)
		}
		mu.Unlock()
		if _, statErr := os.Lstat(filepath.Join(exportRoot, "R2_Retry_Folder")); !errors.Is(statErr, os.ErrNotExist) {
			t.Fatalf("expected create_new targetDir cleaned up after transient pre-publish failure, statErr=%v", statErr)
		}

		// R2-B (2): SIGTERM (ctx canceled during render) -> MUST NOT call /complete(FAILED)!
		sigCtx, sigCancel := context.WithCancel(context.Background())
		mu.Lock()
		render503 = false
		cancelOnRender = true
		renderCancelFn = sigCancel
		mu.Unlock()
		_, err = runner.Execute(sigCtx, "exp_r2_same_id")
		if err == nil || !IsRetryableError(sigCtx, err) {
			t.Fatalf("expected retryable error on SIGTERM cancel, got: %v", err)
		}
		mu.Lock()
		if len(completeCalls) != 0 {
			t.Fatalf("expected zero /complete calls on SIGTERM cancel, got %+v", completeCalls)
		}
		cancelOnRender = false
		complete503Once = true
		mu.Unlock()

		// R2-C (1): Complete disk publish finishes, then CompleteExport(SUCCEEDED) hits HTTP 503.
		_, err = runner.Execute(context.Background(), "exp_r2_same_id")
		if err == nil || !IsRetryableError(context.Background(), err) {
			t.Fatalf("expected retryable 503 from CompleteExport, got: %v", err)
		}
		mu.Lock()
		if len(completeCalls) != 1 || completeCalls[0].Status != "SUCCEEDED" {
			t.Fatalf("expected 1 SUCCEEDED complete attempt that hit 503, got %+v", completeCalls)
		}
		mu.Unlock()

		// R2-C (2): Retry of the EXACT SAME export_id with create_new resumes from verified on-disk receipt and SUCCEEDS!
		res, err := runner.Execute(context.Background(), "exp_r2_same_id")
		if err != nil {
			t.Fatalf("expected create_new idempotent resume to succeed, got: %v", err)
		}
		if res.Receipt == nil || res.Receipt.ExportID != "exp_r2_same_id" {
			t.Fatalf("unexpected resumed receipt: %+v", res.Receipt)
		}
		mu.Lock()
		if len(completeCalls) != 2 || completeCalls[1].Status != "SUCCEEDED" || completeCalls[1].Attempt != 4 {
			t.Fatalf("expected 2nd complete call SUCCEEDED with attempt=4, got %+v", completeCalls)
		}
		mu.Unlock()

		// R2-C negative guard: tampering final .xls invalidates resume -> ErrTargetConflict!
		xlsPath := filepath.Join(exportRoot, "R2_Retry_Folder", "unisoc_V99_aaaaaaaa", "Result_None_None_MonkeyAEE_SPRD_V99_20261219_170000.xls")
		if err := os.WriteFile(xlsPath, []byte("TAMPERED"), 0o644); err != nil {
			t.Fatal(err)
		}
		if _, err := runner.Execute(context.Background(), "exp_r2_same_id"); !errors.Is(err, ErrTargetConflict) {
			t.Fatalf("expected ErrTargetConflict after tampering on-disk final .xls, got: %v", err)
		}
	})

	// N4: ctx-aware flock cancellation & multi-.dbg workDir isolation.
	t.Run("N4_FlockContextCancelAndMultiDbgIsolation", func(t *testing.T) {
		tmp := t.TempDir()
		lockDir := filepath.Join(tmp, "locks")
		if err := os.MkdirAll(lockDir, 0o755); err != nil {
			t.Fatal(err)
		}
		entryDir := filepath.Join(tmp, "db.01.JE")
		if err := os.MkdirAll(entryDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(entryDir, "a.dbg"), []byte("1"), 0o644); err != nil {
			t.Fatal(err)
		}

		// Hold exclusive flock externally and verify EnsureMTKDecExtracted honors ctx cancellation promptly.
		lf, err := os.OpenFile(filepath.Join(lockDir, "global.lock"), os.O_CREATE|os.O_RDWR, 0o644)
		if err != nil {
			t.Fatal(err)
		}
		if err := unix.Flock(int(lf.Fd()), unix.LOCK_EX); err != nil {
			_ = lf.Close()
			t.Fatal(err)
		}
		cCtx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
		defer cancel()
		_, _, _, err = EnsureMTKDecExtracted(cCtx, entryDir, "", lockDir, func(ctx context.Context, dbgPath, workDir string) (string, error) {
			return "", errors.New("should not run while locked")
		})
		_ = unix.Flock(int(lf.Fd()), unix.LOCK_UN)
		_ = lf.Close()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected context.DeadlineExceeded while flock held, got: %v", err)
		}

		// Multiple .dbg files must receive distinct isolated workDir paths.
		if err := os.WriteFile(filepath.Join(entryDir, "b.dbg"), []byte("2"), 0o644); err != nil {
			t.Fatal(err)
		}
		seenDirs := map[string]bool{}
		idx := 0
		dec, _, extracted, err := EnsureMTKDecExtracted(context.Background(), entryDir, "", lockDir, func(ctx context.Context, dbgPath, workDir string) (string, error) {
			seenDirs[workDir] = true
			idx++
			outDec := filepath.Join(workDir, fmt.Sprintf("%s.DEC", filepath.Base(dbgPath)))
			if err := os.MkdirAll(outDec, 0o755); err != nil {
				return "", err
			}
			// Only first .dbg produces __exp_main.txt so FindUniqueDecExpMain stays unique.
			if idx == 1 {
				if err := os.WriteFile(filepath.Join(outDec, "__exp_main.txt"), []byte("ok"), 0o644); err != nil {
					return "", err
				}
			}
			return outDec, nil
		})
		if err != nil || !extracted || dec == "" {
			t.Fatalf("multi-.dbg EnsureMTKDecExtracted failed: dec=%q extracted=%v err=%v", dec, extracted, err)
		}
		if len(seenDirs) != 2 {
			t.Fatalf("expected 2 distinct per-.dbg workDirs, got %d (%v)", len(seenDirs), seenDirs)
		}
	})
}

func TestRunAEEExtractToolRC255AndFourFoldOutputVerification(t *testing.T) {
	writeTool := func(name, body string) string {
		p := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(p, []byte("#!/bin/sh\n"+body+"\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		return p
	}
	makeEntryWithDbg := func() string {
		d := filepath.Join(t.TempDir(), "db.00.JE")
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d, "db.00.JE.dbg"), []byte("fake-dbg"), 0o644); err != nil {
			t.Fatal(err)
		}
		return d
	}

	// 1. MTK vendor aee_extract exits 255 AFTER producing a valid non-empty *.DEC/__exp_main.txt -> MUST SUCCEED (#4199 B11-U5).
	t.Run("RC255WithValidOutputSucceeds", func(t *testing.T) {
		tool := writeTool("aee_rc255_ok", `
mkdir -p "$1.DEC"
printf "Exception Class: Java (JE)\nProcess: com.myos.camera\n" > "$1.DEC/__exp_main.txt"
exit 255
`)
		entry := makeEntryWithDbg()
		dec, expMain, extracted, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if err != nil {
			t.Fatalf("expected rc=255 with valid .DEC/__exp_main.txt to succeed, got: %v", err)
		}
		if !extracted || dec != "db.00.JE.dbg.DEC" || !strings.HasSuffix(expMain, "__exp_main.txt") {
			t.Fatalf("unexpected extraction result: dec=%q expMain=%q extracted=%v", dec, expMain, extracted)
		}
	})

	// 2. rc=255 with NO .DEC or blank __exp_main.txt -> MUST FAIL CLOSED with ErrDecMissing (R1: preserve sentinel!).
	t.Run("RC255WithoutOutputFailsClosed", func(t *testing.T) {
		tool := writeTool("aee_rc255_fail", `exit 255`)
		entry := makeEntryWithDbg()
		_, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on rc=255 without .DEC output, got: %v", err)
		}
		if got := classifyErrorCode(err); got != "delivery_dec_missing" {
			t.Fatalf("expected classifyErrorCode=delivery_dec_missing, got %q", got)
		}
	})

	// 2b. R1: rc=255 + blank __exp_main.txt -> MUST preserve ErrDecMissing sentinel and classify as delivery_dec_missing.
	t.Run("RC255BlankExpMainPreservesErrDecMissing", func(t *testing.T) {
		tool := writeTool("aee_rc255_blank", `
mkdir -p "$1.DEC"
printf "   \n\t\n" > "$1.DEC/__exp_main.txt"
exit 255
`)
		entry := makeEntryWithDbg()
		_, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on rc=255 blank __exp_main.txt, got: %v", err)
		}
		if got := classifyErrorCode(err); got != "delivery_dec_missing" {
			t.Fatalf("expected classifyErrorCode=delivery_dec_missing, got %q", got)
		}
	})

	// 2c. R1: rc=255 + symlink inside .DEC -> MUST preserve ErrSymlinkRejected sentinel and classify as delivery_symlink_rejected.
	t.Run("RC255SymlinkInsideDecPreservesErrSymlinkRejected", func(t *testing.T) {
		tool := writeTool("aee_rc255_symlink", `
mkdir -p "$1.DEC"
printf "Exception Class: Java\n" > "$1.DEC/__exp_main.txt"
ln -s /etc/passwd "$1.DEC/evil_link"
exit 255
`)
		entry := makeEntryWithDbg()
		_, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if !errors.Is(err, ErrSymlinkRejected) {
			t.Fatalf("expected ErrSymlinkRejected on rc=255 symlink inside .DEC, got: %v", err)
		}
		if got := classifyErrorCode(err); got != "delivery_symlink_rejected" {
			t.Fatalf("expected classifyErrorCode=delivery_symlink_rejected, got %q", got)
		}
	})

	// 3. rc=0 with blank __exp_main.txt -> MUST FAIL CLOSED.
	t.Run("RC0BlankExpMainFailsClosed", func(t *testing.T) {
		tool := writeTool("aee_rc0_blank", `
mkdir -p "$1.DEC"
printf "   \n\t\n" > "$1.DEC/__exp_main.txt"
exit 0
`)
		entry := makeEntryWithDbg()
		if _, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil); !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on blank __exp_main.txt, got: %v", err)
		}
	})

	// 4. rc=0 with invalid UTF-8 __exp_main.txt -> MUST FAIL CLOSED.
	t.Run("RC0InvalidUTF8ExpMainFailsClosed", func(t *testing.T) {
		tool := writeTool("aee_rc0_badutf8", `
mkdir -p "$1.DEC"
printf '\377\376\000' > "$1.DEC/__exp_main.txt"
exit 0
`)
		entry := makeEntryWithDbg()
		if _, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil); !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on non-UTF8 __exp_main.txt, got: %v", err)
		}
	})

	// 5. rc=0 with symlink inside .DEC tree -> MUST FAIL CLOSED with ErrSymlinkRejected.
	t.Run("RC0SymlinkInsideDecFailsClosed", func(t *testing.T) {
		tool := writeTool("aee_rc0_symlink", `
mkdir -p "$1.DEC"
printf "ok\n" > "$1.DEC/__exp_main.txt"
ln -s /etc/passwd "$1.DEC/evil_link"
exit 0
`)
		entry := makeEntryWithDbg()
		if _, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil); !errors.Is(err, ErrSymlinkRejected) {
			t.Fatalf("expected ErrSymlinkRejected on symlink inside .DEC, got: %v", err)
		}
	})

	// 6. R2 (#4199 v1.3 B11-U6): chmod 000 nested dir inside .DEC fails closed with ErrDecMissing
	// AND leaves ZERO orphaned /tmp/stp-aee-extract-* directories behind.
	t.Run("R2_Chmod000NestedDirWrapsErrDecMissingAndCleansWorkDir", func(t *testing.T) {
		if os.Geteuid() == 0 {
			t.Skip("chmod 000 EACCES check requires non-root euid")
		}
		customTmp := t.TempDir()
		t.Setenv("TMPDIR", customTmp)
		tool := writeTool("aee_chmod000", `
mkdir -p "$1.DEC/locked_sub/inner"
printf "Exception Class: Java\n" > "$1.DEC/__exp_main.txt"
printf "nested\n" > "$1.DEC/locked_sub/inner/file.txt"
chmod 000 "$1.DEC/locked_sub/inner"
chmod 000 "$1.DEC/locked_sub"
exit 0
`)
		entry := makeEntryWithDbg()
		_, _, _, err := EnsureMTKDecExtracted(context.Background(), entry, tool, filepath.Join(t.TempDir(), "locks"), nil)
		if !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on chmod 000 nested dir, got: %v", err)
		}
		if got := classifyErrorCode(err); got != "delivery_dec_missing" {
			t.Fatalf("expected classifyErrorCode=delivery_dec_missing, got %q", got)
		}
		leftovers, rerr := os.ReadDir(customTmp)
		if rerr != nil {
			t.Fatal(rerr)
		}
		if len(leftovers) != 0 {
			t.Fatalf("expected zero leftover stp-aee-extract-* temp dirs after chmod 000 failure, found %d", len(leftovers))
		}
	})

	// 7. R2 + N3: Direct unit coverage of resolveValidAEEExtractDecDir (preferred/fallback/WalkDir/EACCES).
	t.Run("DirectResolveValidAEEExtractDecDirBranches", func(t *testing.T) {
		// 7a. Direct WalkDir symlink rejection (independent of copyTreeNoSymlinks).
		w1 := t.TempDir()
		d1 := filepath.Join(w1, "db.00.JE.dbg.DEC")
		if err := os.MkdirAll(d1, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(d1, "__exp_main.txt"), []byte("ok\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink("/etc/passwd", filepath.Join(d1, "sneaky_link")); err != nil {
			t.Fatal(err)
		}
		if _, err := resolveValidAEEExtractDecDir(w1, "db.00.JE.dbg"); !errors.Is(err, ErrSymlinkRejected) {
			t.Fatalf("expected direct ErrSymlinkRejected from resolveValidAEEExtractDecDir, got: %v", err)
		}

		// 7b. Preferred .DEC is a symlink -> ErrSymlinkRejected.
		w2 := t.TempDir()
		realDir := filepath.Join(t.TempDir(), "outside")
		_ = os.MkdirAll(realDir, 0o755)
		_ = os.Symlink(realDir, filepath.Join(w2, "db.00.JE.dbg.DEC"))
		if _, err := resolveValidAEEExtractDecDir(w2, "db.00.JE.dbg"); !errors.Is(err, ErrSymlinkRejected) {
			t.Fatalf("expected ErrSymlinkRejected on symlinked preferred .DEC, got: %v", err)
		}

		// 7c. Preferred .DEC is a regular file -> ErrDecMissing.
		w3 := t.TempDir()
		_ = os.WriteFile(filepath.Join(w3, "db.00.JE.dbg.DEC"), []byte("not-a-dir"), 0o644)
		if _, err := resolveValidAEEExtractDecDir(w3, "db.00.JE.dbg"); !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on non-dir preferred .DEC, got: %v", err)
		}

		// 7d. Fallback to single unique alt.DEC when preferred is absent -> succeeds.
		w4 := t.TempDir()
		altDec := filepath.Join(w4, "alt.DEC")
		_ = os.MkdirAll(altDec, 0o755)
		_ = os.WriteFile(filepath.Join(altDec, "__exp_main.txt"), []byte("fallback ok\n"), 0o644)
		if got, err := resolveValidAEEExtractDecDir(w4, "db.00.JE.dbg"); err != nil || got != altDec {
			t.Fatalf("expected fallback unique alt.DEC to succeed, got=%q err=%v", got, err)
		}

		// 7e. Fallback with two *.DEC dirs -> ambiguous -> ErrDecMissing.
		_ = os.MkdirAll(filepath.Join(w4, "alt2.DEC"), 0o755)
		if _, err := resolveValidAEEExtractDecDir(w4, "db.00.JE.dbg"); !errors.Is(err, ErrDecMissing) {
			t.Fatalf("expected ErrDecMissing on ambiguous 2 *.DEC dirs, got: %v", err)
		}

		// 7f. Fallback with *.DEC symlink -> ErrSymlinkRejected.
		w5 := t.TempDir()
		_ = os.Symlink(realDir, filepath.Join(w5, "alt.DEC"))
		if _, err := resolveValidAEEExtractDecDir(w5, "db.00.JE.dbg"); !errors.Is(err, ErrSymlinkRejected) {
			t.Fatalf("expected ErrSymlinkRejected on symlinked fallback *.DEC, got: %v", err)
		}

		// 7g. Non-ENOENT on Lstat(preferred) (chmod 000 workDir) -> ErrDecMissing without falling through.
		if os.Geteuid() != 0 {
			w6 := filepath.Join(t.TempDir(), "unsearchable")
			_ = os.MkdirAll(filepath.Join(w6, "alt.DEC"), 0o755)
			_ = os.Chmod(w6, 0o000)
			defer func() { _ = safeRemoveAllNoFollow(w6) }()
			if _, err := resolveValidAEEExtractDecDir(w6, "db.00.JE.dbg"); !errors.Is(err, ErrDecMissing) {
				t.Fatalf("expected ErrDecMissing on EACCES Lstat(preferred), got: %v", err)
			}
		}
	})

	// 8. R2: safeRemoveAllNoFollow removes chmod 000 trees while NEVER touching symlink targets outside root.
	t.Run("SafeRemoveAllNoFollowDoesNotFollowSymlinks", func(t *testing.T) {
		outside := filepath.Join(t.TempDir(), "outside.txt")
		if err := os.WriteFile(outside, []byte("keep-me"), 0o400); err != nil {
			t.Fatal(err)
		}
		target := filepath.Join(t.TempDir(), "rm_root")
		sub := filepath.Join(target, "locked")
		_ = os.MkdirAll(sub, 0o755)
		_ = os.Symlink(outside, filepath.Join(sub, "link_out"))
		_ = os.Chmod(sub, 0o000)
		if err := safeRemoveAllNoFollow(target); err != nil {
			t.Fatalf("safeRemoveAllNoFollow failed: %v", err)
		}
		if _, err := os.Lstat(target); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected target removed, lstat err=%v", err)
		}
		fi, err := os.Lstat(outside)
		if err != nil {
			t.Fatalf("outside file disappeared: %v", err)
		}
		if fi.Mode().Perm() != 0o400 {
			t.Fatalf("outside symlink target mode was mutated: got %o want 400", fi.Mode().Perm())
		}
	})

	// 9. N1: Streaming UTF-8 validation supports > 16 MiB __exp_main.txt including multi-byte runes across 64 KiB boundary.
	t.Run("N1_StreamingUTF8AcceptsOver16MiBExpMain", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), "__exp_main.txt")
		f, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
		if err != nil {
			t.Fatal(err)
		}
		// Place a 3-byte Chinese UTF-8 rune spanning the exact 65536-byte chunk boundary.
		chunk := bytes.Repeat([]byte("a"), 65535)
		if _, err := f.Write(chunk); err != nil {
			_ = f.Close()
			t.Fatal(err)
		}
		if _, err := f.Write([]byte("中")); err != nil {
			_ = f.Close()
			t.Fatal(err)
		}
		pad := bytes.Repeat([]byte("b"), 1024*1024)
		for i := 0; i < 16; i++ {
			if _, err := f.Write(pad); err != nil {
				_ = f.Close()
				t.Fatal(err)
			}
		}
		if err := f.Close(); err != nil {
			t.Fatal(err)
		}
		if err := verifyValidUTF8NonBlankFileNoFollow(p); err != nil {
			t.Fatalf("expected >16MiB valid UTF-8 __exp_main.txt to pass streaming verification, got: %v", err)
		}
	})
}
