package exporter

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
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
	"github.com/nats-io/nats.go/jetstream"
)

type u5Entry = struct {
	Name     string
	Body     []byte
	Typeflag byte
	Linkname string
}

func u5BuildTar(t *testing.T, entries ...u5Entry) ([]byte, string) {
	t.Helper()
	return buildTarZstd(t, entries)
}

// u5FakeCP is a minimal control-plane stub for Runner tests.
type u5FakeCP struct {
	mu            sync.Mutex
	attempts      int
	claimTemplate ClaimResponse
	current       ClaimResponse
	sliceDirs     map[string]string
	renderedPaths []string
	completeCalls []CompleteRequest
}

func newU5FakeCP(t *testing.T, claim ClaimResponse) (*u5FakeCP, *httptest.Server) {
	t.Helper()
	cp := &u5FakeCP{
		claimTemplate: claim,
		sliceDirs:     make(map[string]string),
	}
	for _, sl := range claim.Slices {
		cp.sliceDirs[sl.SliceKey] = sl.SliceDirName
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-STP-Exporter-Token") != "secret-token" {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"detail":{"code":"delivery_exporter_unauthorized","message":"bad token"}}`))
			return
		}
		parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
		exportID := "exp_u5"
		if len(parts) >= 5 {
			exportID = parts[4]
		}
		switch {
		case strings.HasSuffix(r.URL.Path, "/claim"):
			cp.mu.Lock()
			cp.attempts++
			resp := cp.claimTemplate
			resp.ExportID = exportID
			resp.Attempt = cp.attempts
			cp.current = resp
			cp.mu.Unlock()
			_ = json.NewEncoder(w).Encode(map[string]any{"data": resp, "error": nil})

		case strings.HasSuffix(r.URL.Path, "/render-final-xls"):
			var req RenderFinalXlsRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			cp.mu.Lock()
			cur := cp.current
			cp.renderedPaths = nil
			var outSlices []RenderedFinalXlsSlice
			for _, sl := range req.Slices {
				for _, rp := range sl.ResolvedPaths {
					cp.renderedPaths = append(cp.renderedPaths, rp.VendorPath)
				}
				xlsBytes := []byte("U5-FAKE-XLS:" + sl.SliceKey)
				sum := sha256.Sum256(xlsBytes)
				prefix := "Result_None_None_MonkeyAEE_SH_"
				if strings.HasPrefix(sl.SliceKey, "unisoc__") {
					prefix = "Result_None_None_MonkeyAEE_SPRD_"
				}
				outSlices = append(outSlices, RenderedFinalXlsSlice{
					SliceKey:     sl.SliceKey,
					SliceDirName: cp.sliceDirs[sl.SliceKey],
					Filename:     prefix + "20261223_100000.xls",
					SHA256:       hex.EncodeToString(sum[:]),
					SizeBytes:    int64(len(xlsBytes)),
					ContentB64:   base64.StdEncoding.EncodeToString(xlsBytes),
				})
			}
			cp.mu.Unlock()
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": RenderFinalXlsResponse{
					ExportID:       exportID,
					PackageID:      cur.PackageID,
					ManifestSHA256: cur.ManifestSHA256,
					Attempt:        req.Attempt,
					TSCompact:      "20261223_100000",
					Slices:         outSlices,
				},
				"error": nil,
			})

		case strings.HasSuffix(r.URL.Path, "/complete"):
			var req CompleteRequest
			_ = json.NewDecoder(r.Body).Decode(&req)
			cp.mu.Lock()
			cp.completeCalls = append(cp.completeCalls, req)
			cp.mu.Unlock()
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data":  ExportStatusOut{ExportID: exportID, Status: req.Status, Attempt: req.Attempt},
				"error": nil,
			})
		}
	}))
	t.Cleanup(srv.Close)
	return cp, srv
}

func (c *u5FakeCP) rendered() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]string(nil), c.renderedPaths...)
}

type u5CountingExecutor struct {
	calls atomic.Int64
}

func (e *u5CountingExecutor) Execute(_ context.Context, _ string) (*ExecuteResult, error) {
	e.calls.Add(1)
	return nil, &TransientError{Err: errors.New("injected control-plane outage")}
}

// U5 (#4624 §3 U5 3(a) / §4.2 U5 #3a Go side): the STP_JOBS pull consumer must not drop a
// transient export after the old 10-delivery (~50s) window; retries must continue well past 10.
func TestU5DaemonRetriesBeyondTenDeliveries(t *testing.T) {
	storeDir := t.TempDir()
	srv := startEmbeddedNATS(t, -1, storeDir)
	defer srv.Shutdown()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	client, err := natsclient.Connect(ctx, natsclient.Config{
		URL:           srv.ClientURL(),
		HostID:        "exporter-u5-daemon",
		ReconnectWait: 50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("connect nats: %v", err)
	}
	defer client.Close()

	if _, err := client.JetStream().CreateStream(ctx, jetstream.StreamConfig{
		Name:     natsclient.StreamJobs,
		Subjects: []string{"stp.jobs.>"},
	}); err != nil {
		t.Fatalf("create STP_JOBS stream: %v", err)
	}

	exec := &u5CountingExecutor{}
	loopDone := make(chan error, 1)
	go func() {
		loopDone <- ConsumeExportJobs(ctx, client, exec, DaemonConfig{
			FetchMaxWait:       50 * time.Millisecond,
			AckWait:            500 * time.Millisecond,
			InProgressInterval: 200 * time.Millisecond,
			NakDelay:           15 * time.Millisecond,
			Logger:             slog.New(slog.NewTextHandler(io.Discard, nil)),
		})
	}()

	payload, _ := json.Marshal(DispatchMessage{
		Schema:        ExportDispatchSchema,
		SchemaVersion: ExportDispatchSchemaVersion,
		ExportID:      "exp_u5_retry_window",
	})
	if _, err := client.JetStream().Publish(ctx, DefaultExportSubject, payload); err != nil {
		t.Fatalf("publish dispatch: %v", err)
	}

	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) && exec.calls.Load() <= 10 {
		time.Sleep(10 * time.Millisecond)
	}
	calls := exec.calls.Load()
	cancel()
	select {
	case <-loopDone:
	case <-time.After(3 * time.Second):
		t.Fatal("consumer loop did not exit on cancel")
	}
	if calls <= 10 {
		t.Fatalf("expected transient dispatch to be retried more than 10 times, got %d deliveries", calls)
	}
}

// U5 (#4624 §3 U5 3(b) / §4.2 U5 #3b Go side): duplicate (serial, entry) within one slice
// must reuse the same destination when non-.DEC inventories match, and deterministically
// disambiguate divergent content with a safe entry__<sha8> directory.
func TestU5RunnerReuseDirCollisionSameContentAndDivergentContent(t *testing.T) {
	t.Run("UNISOC", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		manifestSHA := strings.Repeat("d", 64)

		shareA, shaA := u5BuildTar(t,
			u5Entry{Name: "ZZ_INTERNAL", Body: []byte("A-ZZ")},
			u5Entry{Name: "unievent_info", Body: []byte("shared-content")},
		)
		// Same non-.DEC inventory, different tar order => different archive sha256.
		shareA2, shaA2 := u5BuildTar(t,
			u5Entry{Name: "unievent_info", Body: []byte("shared-content")},
			u5Entry{Name: "ZZ_INTERNAL", Body: []byte("A-ZZ")},
		)
		if shaA == shaA2 {
			t.Fatalf("expected distinct archive sha for reordered tar entries")
		}
		shareB, shaB := u5BuildTar(t,
			u5Entry{Name: "ZZ_INTERNAL", Body: []byte("B-ZZ")},
			u5Entry{Name: "unievent_info", Body: []byte("divergent-content")},
		)

		objects := map[string][]byte{
			"/a.tar.zst":  shareA,
			"/a2.tar.zst": shareA2,
			"/b.tar.zst":  shareB,
		}
		s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, ok := objects[r.URL.Path]
			if !ok {
				http.NotFound(w, r)
				return
			}
			_, _ = w.Write(raw)
		}))
		defer s3Srv.Close()

		claim := ClaimResponse{
			PackageID:        "dlv_u5_collision",
			RootPlanRunID:    5001,
			ManifestSHA256:   manifestSHA,
			TargetFolderName: "U5_Collision_Target",
			MergeStrategy:    "create_new",
			VendorPathPrefix: "/home/jxtinno",
			Slices: []ClaimSlice{{
				SliceKey:     "unisoc__V56_eeeeeeee",
				Platform:     "unisoc",
				BuildVersion: "P532AA-V56",
				BuildSlug:    "V56_eeeeeeee",
				SliceDirName: "unisoc_V56_eeeeeeee",
				IssueCount:   3,
				Representatives: []ClaimRepresentative{
					{
						IssueIndex: 1, OccurrenceKey: "occ-u5-1", Serial: "SER1", Entry: "ANR.4001",
						ObjectKey: "runs/5001/a.tar.zst", SHA256: shaA, SizeBytes: int64(len(shareA)),
						PresignedGetURL: s3Srv.URL + "/a.tar.zst",
					},
					{
						IssueIndex: 2, OccurrenceKey: "occ-u5-2", Serial: "SER1", Entry: "ANR.4001",
						ObjectKey: "runs/5001/a2.tar.zst", SHA256: shaA2, SizeBytes: int64(len(shareA2)),
						PresignedGetURL: s3Srv.URL + "/a2.tar.zst",
					},
					{
						IssueIndex: 3, OccurrenceKey: "occ-u5-3", Serial: "SER1", Entry: "ANR.4001",
						ObjectKey: "runs/5001/b.tar.zst", SHA256: shaB, SizeBytes: int64(len(shareB)),
						PresignedGetURL: s3Srv.URL + "/b.tar.zst",
					},
				},
			}},
		}
		cp, cpSrv := newU5FakeCP(t, claim)
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatalf("NewRunner: %v", err)
		}

		res, err := runner.Execute(context.Background(), "exp_u5_collision")
		if err != nil {
			t.Fatalf("Execute failed on same-slice (serial, entry) collision: %v", err)
		}
		if res.Receipt == nil || len(res.Receipt.Slices) != 1 || len(res.Receipt.Slices[0].Representatives) != 3 {
			t.Fatalf("unexpected receipt: %+v", res.Receipt)
		}
		reps := res.Receipt.Slices[0].Representatives
		if reps[0].Action != "copied" || reps[1].Action != "skipped" || reps[2].Action != "copied" {
			t.Fatalf("unexpected actions: %q %q %q", reps[0].Action, reps[1].Action, reps[2].Action)
		}
		if reps[2].Entry != "ANR.4001" {
			t.Fatalf("receipt entry identity should remain manifest entry, got %q", reps[2].Entry)
		}
		plainVP := "/home/jxtinno/U5_Collision_Target/unisoc_V56_eeeeeeee/SER1/ANR.4001/"
		suffixedVP := fmt.Sprintf(
			"/home/jxtinno/U5_Collision_Target/unisoc_V56_eeeeeeee/SER1/ANR.4001__%s/",
			shaB[:8],
		)
		wantPaths := []string{plainVP, plainVP, suffixedVP}
		gotPaths := cp.rendered()
		if len(gotPaths) != len(wantPaths) {
			t.Fatalf("expected %d rendered paths, got %v", len(wantPaths), gotPaths)
		}
		for i := range wantPaths {
			if gotPaths[i] != wantPaths[i] {
				t.Errorf("path[%d] = %q, want %q", i, gotPaths[i], wantPaths[i])
			}
		}
		plainBody, err := os.ReadFile(filepath.Join(
			exportRoot, "U5_Collision_Target", "unisoc_V56_eeeeeeee", "SER1", "ANR.4001", "unievent_info",
		))
		if err != nil || string(plainBody) != "shared-content" {
			t.Fatalf("plain destination content mismatch: %q err=%v", string(plainBody), err)
		}
		suffixedBody, err := os.ReadFile(filepath.Join(
			exportRoot, "U5_Collision_Target", "unisoc_V56_eeeeeeee", "SER1",
			"ANR.4001__"+shaB[:8], "unievent_info",
		))
		if err != nil || string(suffixedBody) != "divergent-content" {
			t.Fatalf("suffixed destination content mismatch: %q err=%v", string(suffixedBody), err)
		}
	})

	t.Run("MTK", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		manifestSHA := strings.Repeat("e", 64)

		mtk1, shaM1 := u5BuildTar(t,
			u5Entry{Name: "db.01.JE.dbg", Body: []byte("dbg-v1")},
		)
		mtk2, shaM2 := u5BuildTar(t,
			u5Entry{Name: "db.01.JE.dbg", Body: []byte("dbg-v2")},
		)

		objects := map[string][]byte{"/m1.tar.zst": mtk1, "/m2.tar.zst": mtk2}
		s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, ok := objects[r.URL.Path]
			if !ok {
				http.NotFound(w, r)
				return
			}
			_, _ = w.Write(raw)
		}))
		defer s3Srv.Close()

		claim := ClaimResponse{
			PackageID:        "dlv_u5_collision_mtk",
			RootPlanRunID:    5002,
			ManifestSHA256:   manifestSHA,
			TargetFolderName: "U5_Collision_MTK",
			MergeStrategy:    "create_new",
			VendorPathPrefix: "/home/jxtinno",
			Slices: []ClaimSlice{{
				SliceKey:     "mtk__V150_ffffffff",
				Platform:     "mtk",
				BuildVersion: "MLD-V150",
				BuildSlug:    "V150_ffffffff",
				SliceDirName: "mtk_V150_ffffffff",
				IssueCount:   2,
				Representatives: []ClaimRepresentative{
					{
						IssueIndex: 1, OccurrenceKey: "occ-u5-m1", Serial: "SER2", Entry: "db.01.JE",
						ObjectKey: "runs/5002/m1.tar.zst", SHA256: shaM1, SizeBytes: int64(len(mtk1)),
						PresignedGetURL: s3Srv.URL + "/m1.tar.zst",
					},
					{
						IssueIndex: 2, OccurrenceKey: "occ-u5-m2", Serial: "SER2", Entry: "db.01.JE",
						ObjectKey: "runs/5002/m2.tar.zst", SHA256: shaM2, SizeBytes: int64(len(mtk2)),
						PresignedGetURL: s3Srv.URL + "/m2.tar.zst",
					},
				},
			}},
		}
		cp, cpSrv := newU5FakeCP(t, claim)
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			DecLockDir: filepath.Join(t.TempDir(), "lock"),
			DecExtractHook: func(_ context.Context, dbgPath, workDir string) (string, error) {
				decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
				if err := os.MkdirAll(decDir, 0o755); err != nil {
					return "", err
				}
				if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("extracted"), 0o644); err != nil {
					return "", err
				}
				return decDir, nil
			},
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatalf("NewRunner: %v", err)
		}
		if _, err := runner.Execute(context.Background(), "exp_u5_collision_mtk"); err != nil {
			t.Fatalf("Execute failed on MTK same-slice collision: %v", err)
		}
		plainVP := "/home/jxtinno/U5_Collision_MTK/mtk_V150_ffffffff/SER2/aee_exp/db.01.JE/db.01.JE.dbg.DEC/__exp_main.txt"
		suffixedVP := fmt.Sprintf(
			"/home/jxtinno/U5_Collision_MTK/mtk_V150_ffffffff/SER2/aee_exp/db.01.JE__%s/db.01.JE.dbg.DEC/__exp_main.txt",
			shaM2[:8],
		)
		got := cp.rendered()
		if len(got) != 2 || got[0] != plainVP || got[1] != suffixedVP {
			t.Fatalf("unexpected MTK rendered paths: %v", got)
		}
	})
}

// U5 (#4624 §3 U5 3(c) / §4.2 U5 #3c): ALL slices' archives must be downloaded and SHA-256
// verified BEFORE any long-running aee_extract, so a slice-1 extraction exceeding the
// presigned GET TTL never causes a later slice's download to hit HTTP 403.
func TestU5RunnerPrefetchesAllSlicesBeforeAEEExtract(t *testing.T) {
	exportRoot := filepath.Join(t.TempDir(), "smb_export")
	manifestSHA := strings.Repeat("f", 64)

	mtkTar, mtkSHA := u5BuildTar(t,
		u5Entry{Name: "db.01.JE.dbg", Body: []byte("dbg-payload")},
	)
	uniTar, uniSHA := u5BuildTar(t,
		u5Entry{Name: "unievent_info", Body: []byte("ANR com.demo.u5")},
	)

	var expired atomic.Bool
	var slice2Hits atomic.Int64
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/mtk.tar.zst":
			_, _ = w.Write(mtkTar)
		case "/uni.tar.zst":
			slice2Hits.Add(1)
			if expired.Load() {
				w.WriteHeader(http.StatusForbidden)
				_, _ = w.Write([]byte("Request has expired"))
				return
			}
			_, _ = w.Write(uniTar)
		default:
			http.NotFound(w, r)
		}
	}))
	defer s3Srv.Close()

	claim := ClaimResponse{
		PackageID:        "dlv_u5_presign",
		RootPlanRunID:    5003,
		ManifestSHA256:   manifestSHA,
		TargetFolderName: "U5_Presign_Target",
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
					IssueIndex: 1, OccurrenceKey: "occ-u5-pre-1", Serial: "SER3", Entry: "db.01.JE",
					ObjectKey: "runs/5003/mtk.tar.zst", SHA256: mtkSHA, SizeBytes: int64(len(mtkTar)),
					PresignedGetURL: s3Srv.URL + "/mtk.tar.zst",
				}},
			},
			{
				SliceKey:     "unisoc__V56_22222222",
				Platform:     "unisoc",
				BuildVersion: "P532AA-V56",
				BuildSlug:    "V56_22222222",
				SliceDirName: "unisoc_V56_22222222",
				IssueCount:   1,
				Representatives: []ClaimRepresentative{{
					IssueIndex: 1, OccurrenceKey: "occ-u5-pre-2", Serial: "SER4", Entry: "ANR.4001",
					ObjectKey: "runs/5003/uni.tar.zst", SHA256: uniSHA, SizeBytes: int64(len(uniTar)),
					PresignedGetURL: s3Srv.URL + "/uni.tar.zst",
				}},
			},
		},
	}
	cp, cpSrv := newU5FakeCP(t, claim)

	var hookCalls atomic.Int32
	runner, err := NewRunner(RunnerConfig{
		HostID:     "storage-831",
		ExportRoot: exportRoot,
		DecLockDir: filepath.Join(t.TempDir(), "lock"),
		DecExtractHook: func(_ context.Context, dbgPath, workDir string) (string, error) {
			hookCalls.Add(1)
			// Simulate slice-1 aee_extract outlasting the 900s presigned GET TTL:
			// any S3 download attempted after this point receives HTTP 403.
			expired.Store(true)
			decDir := filepath.Join(workDir, filepath.Base(dbgPath)+".DEC")
			if err := os.MkdirAll(decDir, 0o755); err != nil {
				return "", err
			}
			if err := os.WriteFile(filepath.Join(decDir, "__exp_main.txt"), []byte("extracted"), 0o644); err != nil {
				return "", err
			}
			return decDir, nil
		},
	}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
	if err != nil {
		t.Fatalf("NewRunner: %v", err)
	}

	if _, err := runner.Execute(context.Background(), "exp_u5_presign"); err != nil {
		t.Fatalf("Execute failed when slice-1 extraction outlived slice-2 presign TTL: %v", err)
	}
	if hookCalls.Load() != 1 {
		t.Fatalf("expected DecExtractHook called once, got %d", hookCalls.Load())
	}
	if !expired.Load() {
		t.Fatalf("expected hook to mark slice-2 presigned URL expired")
	}
	if slice2Hits.Load() != 1 {
		t.Fatalf("expected slice-2 archive to be downloaded exactly once before extraction, got %d", slice2Hits.Load())
	}
	if got := cp.rendered(); len(got) != 2 {
		t.Fatalf("expected 2 rendered paths, got %v", got)
	}
}

// U5 (#4624 第 2 轮复核 C 提示): all-slices prefetch must keep the scratch disk peak bounded
// by the existing limit budget and always remove scratchDir / newly created targetDir on failure.
func TestU5RunnerScratchCapAndCleanupOnFailure(t *testing.T) {
	buildClaim := func(s3URL string, sha1 string, tar1 []byte, sha2 string, tar2 []byte) ClaimResponse {
		return ClaimResponse{
			PackageID:        "dlv_u5_scratch",
			RootPlanRunID:    5004,
			ManifestSHA256:   strings.Repeat("a", 64),
			TargetFolderName: "U5_Scratch_Target",
			MergeStrategy:    "create_new",
			VendorPathPrefix: "/home/jxtinno",
			Slices: []ClaimSlice{
				{
					SliceKey:     "unisoc__V56_11111111",
					Platform:     "unisoc",
					BuildVersion: "P532AA-V56",
					BuildSlug:    "V56_11111111",
					SliceDirName: "unisoc_V56_11111111",
					IssueCount:   1,
					Representatives: []ClaimRepresentative{{
						IssueIndex: 1, OccurrenceKey: "occ-u5-scratch-1", Serial: "SER5", Entry: "ANR.5001",
						ObjectKey: "runs/5004/s1.tar.zst", SHA256: sha1, SizeBytes: int64(len(tar1)),
						PresignedGetURL: s3URL + "/s1.tar.zst",
					}},
				},
				{
					SliceKey:     "unisoc__V57_22222222",
					Platform:     "unisoc",
					BuildVersion: "P532AA-V57",
					BuildSlug:    "V57_22222222",
					SliceDirName: "unisoc_V57_22222222",
					IssueCount:   1,
					Representatives: []ClaimRepresentative{{
						IssueIndex: 1, OccurrenceKey: "occ-u5-scratch-2", Serial: "SER6", Entry: "ANR.5002",
						ObjectKey: "runs/5004/s2.tar.zst", SHA256: sha2, SizeBytes: int64(len(tar2)),
						PresignedGetURL: s3URL + "/s2.tar.zst",
					}},
				},
			},
		}
	}

	t1, sha1 := u5BuildTar(t, u5Entry{Name: "unievent_info", Body: []byte("scratch-one")})
	t2, sha2 := u5BuildTar(t, u5Entry{Name: "unievent_info", Body: []byte("scratch-two")})

	t.Run("AggregateScratchCap", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		workDir := filepath.Join(t.TempDir(), "work")
		objects := map[string][]byte{"/s1.tar.zst": t1, "/s2.tar.zst": t2}
		s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, ok := objects[r.URL.Path]
			if !ok {
				http.NotFound(w, r)
				return
			}
			_, _ = w.Write(raw)
		}))
		defer s3Srv.Close()
		claim := buildClaim(s3Srv.URL, sha1, t1, sha2, t2)
		_, cpSrv := newU5FakeCP(t, claim)
		capBytes := int64(len(t1) + len(t2) - 1)
		if capBytes < int64(len(t1)) || capBytes < int64(len(t2)) {
			t.Fatalf("test cap too small for per-archive check: cap=%d", capBytes)
		}
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			WorkDir:    workDir,
			Limits:     ExtractLimits{MaxExtractedBytes: capBytes},
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatalf("NewRunner: %v", err)
		}
		if _, err := runner.Execute(context.Background(), "exp_u5_scratch_cap"); !errors.Is(err, ErrArchiveLimitExceeded) {
			t.Fatalf("expected ErrArchiveLimitExceeded for aggregate scratch cap, got: %v", err)
		}
		entries, rerr := os.ReadDir(workDir)
		if rerr != nil {
			t.Fatalf("read work dir: %v", rerr)
		}
		if len(entries) != 0 {
			t.Fatalf("expected scratchDir fully removed after failure, leftovers: %d", len(entries))
		}
		if _, statErr := os.Lstat(filepath.Join(exportRoot, "U5_Scratch_Target")); !errors.Is(statErr, os.ErrNotExist) {
			t.Fatalf("expected created target folder cleaned after failure, statErr=%v", statErr)
		}
	})

	t.Run("DownloadDigestFailureCleansScratch", func(t *testing.T) {
		exportRoot := filepath.Join(t.TempDir(), "smb_export")
		workDir := filepath.Join(t.TempDir(), "work")
		tampered := append([]byte(nil), t2...)
		tampered[len(tampered)-1] ^= 0xff
		objects := map[string][]byte{"/s1.tar.zst": t1, "/s2.tar.zst": tampered}
		s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, ok := objects[r.URL.Path]
			if !ok {
				http.NotFound(w, r)
				return
			}
			_, _ = w.Write(raw)
		}))
		defer s3Srv.Close()
		claim := buildClaim(s3Srv.URL, sha1, t1, sha2, t2)
		_, cpSrv := newU5FakeCP(t, claim)
		runner, err := NewRunner(RunnerConfig{
			HostID:     "storage-831",
			ExportRoot: exportRoot,
			WorkDir:    workDir,
		}, NewControlPlaneClient(cpSrv.URL, "secret-token", cpSrv.Client()), s3Srv.Client())
		if err != nil {
			t.Fatalf("NewRunner: %v", err)
		}
		if _, err := runner.Execute(context.Background(), "exp_u5_scratch_digest"); !errors.Is(err, ErrDigestMismatch) {
			t.Fatalf("expected ErrDigestMismatch on tampered second archive, got: %v", err)
		}
		entries, rerr := os.ReadDir(workDir)
		if rerr != nil {
			t.Fatalf("read work dir: %v", rerr)
		}
		if len(entries) != 0 {
			t.Fatalf("expected scratchDir fully removed after digest failure, leftovers: %d", len(entries))
		}
	})
}
