package updater

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func sha256Bytes(b []byte) string {
	s := sha256.Sum256(b)
	return hex.EncodeToString(s[:])
}

func startEmbeddedNATSForUpdater(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	srv, err := natsserver.NewServer(&natsserver.Options{
		Host:      "127.0.0.1",
		Port:      port,
		JetStream: true,
		StoreDir:  t.TempDir(),
		NoLog:     true,
		NoSigs:    true,
	})
	if err != nil {
		t.Fatalf("NewServer: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatalf("embedded NATS did not start")
	}
	t.Cleanup(func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	})
	return fmt.Sprintf("nats://127.0.0.1:%d", port)
}

func TestApplyReleaseSecurityGuardsAndAtomicSwap(t *testing.T) {
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Payload := []byte("#!/bin/sh\necho v1\n")
	v2Payload := []byte("#!/bin/sh\necho v2\n")
	v2SHA := sha256Bytes(v2Payload)

	if err := os.WriteFile(binPath, v1Payload, 0o755); err != nil {
		t.Fatalf("WriteFile v1: %v", err)
	}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v2" {
			_, _ = w.Write(v2Payload)
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	var restartCalled atomic.Bool
	mgr, err := NewManager(Config{
		HostID:         "host-upd-1",
		CurrentVersion: "2.0.0",
		BinaryPath:     binPath,
		StateDir:       filepath.Join(t.TempDir(), "updater"),
		OnRestart:      func() { restartCalled.Store(true) },
	}, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	// 1. Forbidden component "stp-agent-priv" MUST be rejected fail-closed (ADR-0037).
	outPriv, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-priv-1",
		TargetVersion:        "2.1.0",
		Component:            "stp-agent-priv",
		PresignedDownloadUrl: srv.URL + "/v2",
		Sha256:               v2SHA,
	})
	if !errors.Is(err, ErrComponentForbidden) || outPriv.Switched || outPriv.Result == nil {
		t.Fatalf("expected ErrComponentForbidden for stp-agent-priv, got out=%+v err=%v", outPriv, err)
	}

	// 2. Checksum mismatch MUST fail closed and leave live v1 binary intact.
	badSHA := "0000000000000000000000000000000000000000000000000000000000000000"
	outBad, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-bad-sha",
		TargetVersion:        "2.1.0",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL + "/v2",
		Sha256:               badSHA,
	})
	if !errors.Is(err, objstore.ErrChecksumMismatch) || outBad.Switched {
		t.Fatalf("expected ErrChecksumMismatch, got out=%+v err=%v", outBad, err)
	}
	gotLive, _ := os.ReadFile(binPath)
	if !bytes.Equal(gotLive, v1Payload) {
		t.Fatalf("checksum mismatch modified live binary!")
	}

	// 3. Same target_version == CurrentVersion is an idempotent no-op.
	outSame, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-same",
		TargetVersion:        "2.0.0",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL + "/v2",
		Sha256:               v2SHA,
	})
	if err != nil || outSame.Switched || outSame.Result.GetDetail() != "already_at_target_version" {
		t.Fatalf("expected idempotent no-op, got out=%+v err=%v", outSame, err)
	}

	// 4. Valid notice downloads, backs up v1 to .prev, writes pending_release.json, swaps atomically.
	outOK, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-2.1.0",
		TargetVersion:        "2.1.0",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL + "/v2",
		Sha256:               v2SHA,
		HealthWindowSeconds:  30,
	})
	if err != nil || !outOK.Switched || !outOK.RestartRequired || !restartCalled.Load() {
		t.Fatalf("ApplyRelease valid failed: out=%+v err=%v restart=%v", outOK, err, restartCalled.Load())
	}
	gotLive, _ = os.ReadFile(binPath)
	if !bytes.Equal(gotLive, v2Payload) {
		t.Fatalf("live binary was not swapped to v2")
	}
	gotBackup, _ := os.ReadFile(binPath + ".prev")
	if !bytes.Equal(gotBackup, v1Payload) {
		t.Fatalf("backup binary .prev does not match v1")
	}

	// 5. Overlapping release while pending_release.json exists MUST return ErrUpdateInProgress
	//    so known-good .prev backup cannot be overwritten by an unverified candidate!
	if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-2.2.0",
		TargetVersion:        "2.2.0",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL + "/v2",
		Sha256:               v2SHA,
	}); !errors.Is(err, ErrUpdateInProgress) {
		t.Fatalf("expected ErrUpdateInProgress on overlapping update, got %v", err)
	}
}

func TestReconcilePendingOnStartupRollbackAndNATSResultFlush(t *testing.T) {
	natsURL := startEmbeddedNATSForUpdater(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	nc, err := natsclient.Connect(ctx, natsclient.Config{URL: natsURL, HostID: "host-rb-1"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer nc.Close()
	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	binDir := t.TempDir()
	stateDir := filepath.Join(t.TempDir(), "updater")
	binPath := filepath.Join(binDir, "stp-agent")
	v1Payload := []byte("known-good-v1-binary")
	v2Payload := []byte("broken-v2-binary")
	if err := os.WriteFile(binPath, v1Payload, 0o755); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(v2Payload)
	}))
	defer srv.Close()

	mgrV1, _ := NewManager(Config{
		HostID:         "host-rb-1",
		CurrentVersion: "2.0.0",
		BinaryPath:     binPath,
		StateDir:       stateDir,
	}, nil)
	if _, err := mgrV1.ApplyRelease(ctx, &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-broken",
		TargetVersion:        "2.1.0-bad",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL,
		Sha256:               sha256Bytes(v2Payload),
	}); err != nil {
		t.Fatalf("ApplyRelease: %v", err)
	}

	// Simulate broken v2 booting up and failing startup health check -> MUST roll back to v1!
	mgrV2, _ := NewManager(Config{
		HostID:         "host-rb-1",
		CurrentVersion: "2.1.0-bad",
		BinaryPath:     binPath,
		StateDir:       stateDir,
	}, nil)
	rbRes, err := mgrV2.ReconcilePendingOnStartup(ctx, 200*time.Millisecond, func(_ context.Context) error {
		return errors.New("simulated NATS auth rejection on v2")
	})
	if !errors.Is(err, ErrRolledBack) || rbRes == nil || !rbRes.GetRolledBack() || rbRes.GetCurrentVersion() != "2.0.0" {
		t.Fatalf("expected rollback to 2.0.0, got res=%+v err=%v", rbRes, err)
	}
	restored, _ := os.ReadFile(binPath)
	if !bytes.Equal(restored, v1Payload) {
		t.Fatalf("binary was not restored to known-good v1 payload")
	}

	// Restored v1 boots up and flushes pending_result.json to STP_EVENTS!
	flushed, err := mgrV1.FlushPendingResult(ctx, nc)
	if !flushed || err != nil {
		t.Fatalf("FlushPendingResult = (%v, %v), want (true, nil)", flushed, err)
	}
	// Verify pending_result.json was cleared after broker ACK.
	if rec, _ := mgrV1.StateStore().LoadPendingResult(); rec != nil {
		t.Fatalf("pending_result.json should be cleared after FlushPendingResult")
	}

	// Control plane consumes AgentReleaseResult on STP_EVENTS.
	stream, _ := nc.JetStream().Stream(ctx, natsclient.StreamEvents)
	cons, err := stream.CreateOrUpdateConsumer(ctx, jetstream.ConsumerConfig{
		Durable:       "cp_rel_listener",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.HostReleaseEventSubject("host-rb-1"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}
	msg, err := cons.Next(jetstream.FetchMaxWait(3 * time.Second))
	if err != nil {
		t.Fatalf("missing AgentReleaseResult on STP_EVENTS: %v", err)
	}
	_ = msg.Ack()
	var env agentv2.Envelope
	if err := proto.Unmarshal(msg.Data(), &env); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	got := env.GetAgentReleaseResult()
	if got == nil || !got.GetRolledBack() || got.GetReleaseId() != "rel-broken" || got.GetCurrentVersion() != "2.0.0" {
		t.Fatalf("unexpected AgentReleaseResult on STP_EVENTS: %+v", got)
	}
}

func TestSupervisorAutoRollbackOnCrashingAndUnhealthyCandidate(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell stub supervisor test runs on Unix")
	}

	t.Run("crashing_candidate_rolls_back_immediately_and_relaunches_v1", func(t *testing.T) {
		binDir := t.TempDir()
		stateDir := filepath.Join(t.TempDir(), "updater")
		binPath := filepath.Join(binDir, "stp-agent")
		markerFile := filepath.Join(binDir, "v1_ran")

		v1Script := fmt.Sprintf("#!/bin/sh\necho ok > %q\nexit 0\n", markerFile)
		v2Crash := "#!/bin/sh\nexit 42\n"
		if err := os.WriteFile(binPath, []byte(v1Script), 0o755); err != nil {
			t.Fatalf("write v1: %v", err)
		}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(v2Crash))
		}))
		defer srv.Close()

		mgr, _ := NewManager(Config{
			HostID:         "host-sup-1",
			CurrentVersion: "2.0.0",
			BinaryPath:     binPath,
			StateDir:       stateDir,
		}, nil)
		if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
			ReleaseId:            "rel-crash",
			TargetVersion:        "2.1.0-crash",
			Component:            ComponentAgent,
			PresignedDownloadUrl: srv.URL,
			Sha256:               sha256Bytes([]byte(v2Crash)),
		}); err != nil {
			t.Fatalf("ApplyRelease: %v", err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		start := time.Now()
		err := RunSupervisor(ctx, SupervisorConfig{
			BinaryPath:         binPath,
			StateDir:           stateDir,
			HealthPollInterval: 50 * time.Millisecond,
			WindowOverride:     500 * time.Millisecond,
			ShutdownGrace:      2 * time.Second,
			HealthProbeFn:      func(_ context.Context, _ string) error { return errors.New("not ready") },
		})
		if err != nil {
			t.Fatalf("RunSupervisor returned err=%v (expected clean exit after restored v1 ran and exited 0)", err)
		}
		if time.Since(start) > 2*time.Second {
			t.Fatalf("rollback took too long (%v); childExited shortcut may be broken", time.Since(start))
		}
		if _, err := os.Stat(markerFile); err != nil {
			t.Fatalf("restored v1 did not execute after rollback: %v", err)
		}
		rec, err := mgr.StateStore().LoadPendingResult()
		if err != nil || rec == nil || !rec.RolledBack || rec.CurrentVersion != "2.0.0" {
			t.Fatalf("expected RolledBack=true pending_result for 2.0.0, got %+v (err=%v)", rec, err)
		}
	})

	t.Run("unhealthy_hanging_candidate_rolls_back_on_window_timeout", func(t *testing.T) {
		binDir := t.TempDir()
		stateDir := filepath.Join(t.TempDir(), "updater")
		binPath := filepath.Join(binDir, "stp-agent")
		markerFile := filepath.Join(binDir, "v1_ran_after_timeout")

		v1Script := fmt.Sprintf("#!/bin/sh\necho ok > %q\nexit 0\n", markerFile)
		v2Hang := "#!/bin/sh\ntrap 'exit 0' TERM\nwhile true; do sleep 1; done\n"
		if err := os.WriteFile(binPath, []byte(v1Script), 0o755); err != nil {
			t.Fatalf("write v1: %v", err)
		}
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(v2Hang))
		}))
		defer srv.Close()

		mgr, _ := NewManager(Config{
			HostID:         "host-sup-2",
			CurrentVersion: "2.0.0",
			BinaryPath:     binPath,
			StateDir:       stateDir,
		}, nil)
		if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
			ReleaseId:            "rel-hang",
			TargetVersion:        "2.1.0-hang",
			Component:            ComponentAgent,
			PresignedDownloadUrl: srv.URL,
			Sha256:               sha256Bytes([]byte(v2Hang)),
		}); err != nil {
			t.Fatalf("ApplyRelease: %v", err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
		defer cancel()
		err := RunSupervisor(ctx, SupervisorConfig{
			BinaryPath:         binPath,
			StateDir:           stateDir,
			HealthPollInterval: 40 * time.Millisecond,
			WindowOverride:     200 * time.Millisecond,
			ShutdownGrace:      500 * time.Millisecond,
			HealthProbeFn:      func(_ context.Context, _ string) error { return errors.New("still unhealthy") },
		})
		if err != nil {
			t.Fatalf("RunSupervisor(hang) returned err=%v", err)
		}
		if _, err := os.Stat(markerFile); err != nil {
			t.Fatalf("restored v1 did not run after hanging candidate rollback: %v", err)
		}
		rec, _ := mgr.StateStore().LoadPendingResult()
		if rec == nil || !rec.RolledBack || !strings.Contains(rec.Detail, "health_window_timeout") {
			t.Fatalf("unexpected rollback record: %+v", rec)
		}
	})

	t.Run("healthy_candidate_promotes_and_clears_pending", func(t *testing.T) {
		binDir := t.TempDir()
		stateDir := filepath.Join(t.TempDir(), "updater")
		binPath := filepath.Join(binDir, "stp-agent")
		v1Script := "#!/bin/sh\nexit 0\n"
		v2Healthy := "#!/bin/sh\nsleep 0.25\nexit 0\n"
		_ = os.WriteFile(binPath, []byte(v1Script), 0o755)
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(v2Healthy))
		}))
		defer srv.Close()

		mgr, _ := NewManager(Config{
			HostID:         "host-sup-3",
			CurrentVersion: "2.0.0",
			BinaryPath:     binPath,
			StateDir:       stateDir,
		}, nil)
		_, _ = mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
			ReleaseId:            "rel-good",
			TargetVersion:        "2.1.0",
			Component:            ComponentAgent,
			PresignedDownloadUrl: srv.URL,
			Sha256:               sha256Bytes([]byte(v2Healthy)),
		})

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := RunSupervisor(ctx, SupervisorConfig{
			BinaryPath:         binPath,
			StateDir:           stateDir,
			HealthPollInterval: 30 * time.Millisecond,
			WindowOverride:     1 * time.Second,
			HealthProbeFn:      func(_ context.Context, _ string) error { return nil },
		}); err != nil {
			t.Fatalf("RunSupervisor(good) err=%v", err)
		}
		if p, _ := mgr.StateStore().LoadPendingRelease(); p != nil {
			t.Fatalf("pending_release.json should be cleared after promotion")
		}
		rec, _ := mgr.StateStore().LoadPendingResult()
		if rec == nil || rec.RolledBack || rec.CurrentVersion != "2.1.0" || rec.Detail != "promoted" {
			t.Fatalf("unexpected promotion record: %+v", rec)
		}
	})

	t.Run("default_ready_marker_verifies_live_child_pid_and_version", func(t *testing.T) {
		binDir := t.TempDir()
		stateDir := filepath.Join(t.TempDir(), "updater")
		binPath := filepath.Join(binDir, "stp-agent")
		v1Script := "#!/bin/sh\nexit 0\n"
		v2Ready := "#!/bin/sh\nprintf '{\"pid\":%d,\"host_id\":\"host-sup-4\",\"agent_version\":\"2.1.0\",\"nats_ok\":true,\"adb_ok\":true,\"capabilities_published\":true,\"ready_at_unix_ms\":1}\\n' \"$$\" > \"$STP_READY_FILE\"\nsleep 0.25\nexit 0\n"
		_ = os.WriteFile(binPath, []byte(v1Script), 0o755)
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write([]byte(v2Ready))
		}))
		defer srv.Close()

		mgr, _ := NewManager(Config{
			HostID:         "host-sup-4",
			CurrentVersion: "2.0.0",
			BinaryPath:     binPath,
			StateDir:       stateDir,
		}, nil)
		if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
			ReleaseId:            "rel-ready-marker",
			TargetVersion:        "2.1.0",
			Component:            ComponentAgent,
			PresignedDownloadUrl: srv.URL,
			Sha256:               sha256Bytes([]byte(v2Ready)),
		}); err != nil {
			t.Fatalf("ApplyRelease: %v", err)
		}

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		// Notice HealthProbeFn is NIL -> exercises the real default ReadyMarker path!
		if err := RunSupervisor(ctx, SupervisorConfig{
			BinaryPath:         binPath,
			StateDir:           stateDir,
			RequireADBHealth:   true,
			HealthPollInterval: 30 * time.Millisecond,
			WindowOverride:     2 * time.Second,
		}); err != nil {
			t.Fatalf("RunSupervisor(default ready marker) err=%v", err)
		}
		if p, _ := mgr.StateStore().LoadPendingRelease(); p != nil {
			t.Fatalf("pending_release.json should be cleared after ReadyMarker promotion")
		}
		rec, _ := mgr.StateStore().LoadPendingResult()
		if rec == nil || rec.RolledBack || rec.CurrentVersion != "2.1.0" || rec.Detail != "promoted" {
			t.Fatalf("unexpected ReadyMarker promotion record: %+v", rec)
		}
	})
}

func TestUpdaterStrictVersionHostIDBackupSHAAndPromotionPersistenceErrors(t *testing.T) {
	// 1. verifyChildReadyMarker MUST reject empty AgentVersion, empty HostID, and wrong HostID (R4).
	readyPath := filepath.Join(t.TempDir(), "ready.json")
	pending := &PendingReleaseState{
		ReleaseID:     "rel-r4",
		HostID:        "host-real",
		TargetVersion: "2.1.0",
	}
	badMarkers := []ReadyMarker{
		{PID: 42, HostID: "host-real", AgentVersion: "", NATSOK: true, CapabilitiesPublished: true},
		{PID: 42, HostID: "WRONG-HOST", AgentVersion: "2.1.0", NATSOK: true, CapabilitiesPublished: true},
		{PID: 42, HostID: "", AgentVersion: "2.1.0", NATSOK: true, CapabilitiesPublished: true},
		{PID: 42, HostID: "host-real", AgentVersion: "2.0.0", NATSOK: true, CapabilitiesPublished: true},
	}
	for i, m := range badMarkers {
		if err := WriteReadyMarker(readyPath, m); err != nil {
			t.Fatalf("WriteReadyMarker(%d): %v", i, err)
		}
		if err := verifyChildReadyMarker(readyPath, 42, pending, false); err == nil {
			t.Fatalf("R4 regression: verifyChildReadyMarker accepted invalid marker #%d: %+v", i, m)
		}
	}

	// 2. restoreBackupAtomic MUST fail closed when PreviousSHA256 is empty (R4).
	backupPath := filepath.Join(t.TempDir(), "stp-agent.prev")
	targetPath := filepath.Join(t.TempDir(), "stp-agent")
	_ = os.WriteFile(backupPath, []byte("v1"), 0o755)
	_ = os.WriteFile(targetPath, []byte("v2"), 0o755)
	if err := restoreBackupAtomic(&PendingReleaseState{
		PreviousBackupPath: backupPath,
		TargetBinaryPath:   targetPath,
		PreviousSHA256:     "",
	}); err == nil {
		t.Fatalf("R4 regression: restoreBackupAtomic skipped checksum validation on empty PreviousSHA256")
	}

	// 3. ReconcilePendingOnStartup MUST fail and roll back when CurrentVersion is empty or HostID mismatches (R4).
	stateDir := filepath.Join(t.TempDir(), "updater")
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Payload := []byte("known-good-v1")
	v2Payload := []byte("candidate-v2")
	_ = os.WriteFile(binPath, v1Payload, 0o755)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(v2Payload)
	}))
	defer srv.Close()

	mgrV1, _ := NewManager(Config{HostID: "host-real", CurrentVersion: "2.0.0", BinaryPath: binPath, StateDir: stateDir}, nil)
	if _, err := mgrV1.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-empty-ver",
		TargetVersion:        "2.1.0",
		Component:            ComponentAgent,
		PresignedDownloadUrl: srv.URL,
		Sha256:               sha256Bytes(v2Payload),
	}); err != nil {
		t.Fatalf("ApplyRelease: %v", err)
	}
	mgrEmptyVer, _ := NewManager(Config{HostID: "host-real", CurrentVersion: "", BinaryPath: binPath, StateDir: stateDir}, nil)
	if _, err := mgrEmptyVer.ReconcilePendingOnStartup(context.Background(), 200*time.Millisecond, func(context.Context) error { return nil }); !errors.Is(err, ErrRolledBack) {
		t.Fatalf("R4 regression: ReconcilePendingOnStartup with empty CurrentVersion must roll back, got err=%v", err)
	}
	if restored, _ := os.ReadFile(binPath); !bytes.Equal(restored, v1Payload) {
		t.Fatalf("expected rollback to v1 after empty CurrentVersion")
	}

	// 4. RunSupervisor MUST NOT swallow SavePendingResult / ClearPendingRelease errors on promotion (R4).
	if runtime.GOOS != "windows" && os.Geteuid() != 0 {
		supState := filepath.Join(t.TempDir(), "sup-ro")
		supBinDir := t.TempDir()
		supBin := filepath.Join(supBinDir, "stp-agent")
		_ = os.WriteFile(supBin, []byte("#!/bin/sh\nsleep 2\nexit 0\n"), 0o755)
		store, _ := OpenStateStore(supState)
		_ = store.SavePendingRelease(&PendingReleaseState{
			ReleaseID:           "rel-ro-promote",
			HostID:              "host-ro",
			Component:           ComponentAgent,
			PreviousVersion:     "2.0.0",
			TargetVersion:       "2.1.0",
			PreviousBackupPath:  supBin,
			PreviousSHA256:      sha256Bytes([]byte("#!/bin/sh\nsleep 2\nexit 0\n")),
			TargetBinaryPath:    supBin,
			TargetSHA256:        sha256Bytes([]byte("#!/bin/sh\nsleep 2\nexit 0\n")),
			HealthWindowSeconds: 5,
		})
		ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
		defer cancel()
		err := RunSupervisor(ctx, SupervisorConfig{
			BinaryPath:         supBin,
			StateDir:           supState,
			HealthPollInterval: 20 * time.Millisecond,
			WindowOverride:     500 * time.Millisecond,
			ShutdownGrace:      500 * time.Millisecond,
			HealthProbeFn: func(_ context.Context, _ string) error {
				// Make stateDir read-only right before promotion writes pending_result.json.
				_ = os.Chmod(supState, 0o500)
				return nil
			},
		})
		_ = os.Chmod(supState, 0o700)
		if err == nil || !strings.Contains(err.Error(), "persist promotion result") {
			t.Fatalf("R4 regression: RunSupervisor swallowed promotion persistence error, got err=%v", err)
		}
	}
}
