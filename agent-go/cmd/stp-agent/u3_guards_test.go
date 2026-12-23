package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/DUElost/stability-test-platform/agent-go/internal/updater"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

type recordingReleasePublisher struct {
	mu       sync.Mutex
	subjects []string
	results  []*agentv2.AgentReleaseResult
}

func (r *recordingReleasePublisher) PublishEventEnvelope(
	_ context.Context,
	subject string,
	_ string,
	env *agentv2.Envelope,
) (*jetstream.PubAck, error) {
	if res := env.GetAgentReleaseResult(); res != nil {
		r.mu.Lock()
		r.subjects = append(r.subjects, subject)
		r.results = append(r.results, proto.Clone(res).(*agentv2.AgentReleaseResult))
		r.mu.Unlock()
	}
	return &jetstream.PubAck{}, nil
}

func (r *recordingReleasePublisher) snapshot() []*agentv2.AgentReleaseResult {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make([]*agentv2.AgentReleaseResult, len(r.results))
	copy(out, r.results)
	return out
}

// TestAgentReleaseNoticeDeferredWhileActiveJobsRunning proves the red-line guard:
// while an engine job is active, AgentReleaseNotice must be intercepted BEFORE
// ApplyRelease() can swap the live binary or write pending_release.json, must not
// request restart, must ACK (no MaxDeliver exhaustion), and must publish an
// AgentReleaseResult with an explicit deferred/busy detail.
func TestAgentReleaseNoticeDeferredWhileActiveJobsRunning(t *testing.T) {
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("live-v1-binary")
	v2Bin := []byte("candidate-v2-binary")
	if err := os.WriteFile(binPath, v1Bin, 0o755); err != nil {
		t.Fatalf("write v1 binary: %v", err)
	}
	v2Sum := sha256.Sum256(v2Bin)
	v2SHA := hex.EncodeToString(v2Sum[:])

	relSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(v2Bin)
	}))
	defer relSrv.Close()

	stateDir := t.TempDir()
	updMgr, err := updater.NewManager(updater.Config{
		HostID:         "host-rel-busy",
		CurrentVersion: "2.0.0",
		BinaryPath:     binPath,
		StateDir:       filepath.Join(stateDir, "updater"),
	}, nil)
	if err != nil {
		t.Fatalf("updater.NewManager: %v", err)
	}

	obStore, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	natsURL := startEmbeddedNATSForDaemon(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	nc, err := natsclient.Connect(ctx, natsclient.Config{URL: natsURL, HostID: "host-rel-busy"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer nc.Close()
	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}
	obDisp, err := outbox.NewDispatcher(obStore, nc, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("outbox.NewDispatcher: %v", err)
	}

	gate := make(chan struct{})
	started := make(chan struct{})
	engMgr, err := engine.NewManager(
		engine.ManagerConfig{HostID: "host-rel-busy"},
		blockExecutor{started: started, gate: gate},
		nc,
		obDisp,
		nil,
		obStore,
	)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}

	relPub := &recordingReleasePublisher{}
	var restartCalls atomic.Int32
	handler := buildCommandHandler(
		engMgr,
		obStore,
		nil,
		updMgr,
		nil,
		relPub,
		nil,
		func() { restartCalls.Add(1) },
		func(string, ...any) {},
	)

	dispatch := &agentv2.StageDispatchCommand{
		CommandId: "busy-job-1", PlanRunId: 1, RootPlanRunId: 1, JobId: 9101,
		HostId: "host-rel-busy", DeviceSerial: "SER-BUSY-1", ExecutionEpoch: 1, LeaseFencingToken: 7,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "wait", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}
	outDispatch := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_StageDispatch{StageDispatch: dispatch}},
	})
	if outDispatch.Disposition != natsclient.CommandAck {
		t.Fatalf("dispatch disposition = %v, want CommandAck", outDispatch.Disposition)
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatalf("job never became active")
	}
	if active := engMgr.ActiveJobCount(); active == 0 {
		t.Fatalf("expected active job count > 0 before release notice")
	}

	notice := &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-busy-1",
		TargetVersion:        "2.1.0",
		Component:            updater.ComponentAgent,
		PresignedDownloadUrl: relSrv.URL,
		Sha256:               v2SHA,
		HealthWindowSeconds:  30,
	}
	outRelease := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_AgentReleaseNotice{AgentReleaseNotice: notice}},
	})
	if outRelease.Disposition != natsclient.CommandAck {
		t.Fatalf("deferred release notice disposition = %v, want CommandAck", outRelease.Disposition)
	}

	close(gate)
	engMgr.Wait()

	live, err := os.ReadFile(binPath)
	if err != nil {
		t.Fatalf("read live binary: %v", err)
	}
	if !bytes.Equal(live, v1Bin) {
		t.Fatalf("active-job release notice overwrote the live binary before ApplyRelease guard")
	}
	if pending, err := updMgr.StateStore().LoadPendingRelease(); err != nil || pending != nil {
		t.Fatalf("pending_release.json must not be written while active jobs are running: pending=%+v err=%v", pending, err)
	}
	if restartCalls.Load() != 0 {
		t.Fatalf("deferred release notice requested restart (%d calls)", restartCalls.Load())
	}

	results := relPub.snapshot()
	if len(results) != 1 {
		t.Fatalf("expected exactly 1 published AgentReleaseResult for deferred notice, got %d", len(results))
	}
	res := results[0]
	if res.GetReleaseId() != "rel-busy-1" || res.GetHostId() != "host-rel-busy" || res.GetComponent() != updater.ComponentAgent {
		t.Fatalf("unexpected deferred result identity: %+v", res)
	}
	if res.GetCurrentVersion() != "2.0.0" || res.GetPreviousVersion() != "2.0.0" || res.GetRolledBack() {
		t.Fatalf("unexpected deferred result versions: %+v", res)
	}
	detail := strings.ToLower(res.GetDetail())
	if !strings.Contains(detail, "deferred") || !strings.Contains(detail, "active") {
		t.Fatalf("deferred result detail lacks explicit busy/deferred reason: %q", res.GetDetail())
	}
}

// startFlakyADBServer emulates a local ADB server whose first failCount
// `host:version` requests fail, then succeeds with protocol version 0x29.
func startFlakyADBServer(t *testing.T, failCount int32) (string, *atomic.Int32) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen fake adb: %v", err)
	}
	var attempts atomic.Int32
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				var hdr [4]byte
				if _, err := io.ReadFull(c, hdr[:]); err != nil {
					return
				}
				n, err := strconv.ParseInt(string(hdr[:]), 16, 32)
				if err != nil || n <= 0 || n > 4096 {
					return
				}
				body := make([]byte, n)
				if _, err := io.ReadFull(c, body); err != nil {
					return
				}
				attempt := attempts.Add(1)
				if strings.TrimSpace(string(body)) == "host:version" && attempt > failCount {
					_, _ = c.Write([]byte("OKAY00040029"))
					return
				}
				_, _ = c.Write([]byte("FAIL0004nope"))
			}(conn)
		}
	}()
	t.Cleanup(func() { _ = ln.Close() })
	// Wait for accept loop shutdown in tests that close the listener early.
	t.Cleanup(func() {
		select {
		case <-done:
		case <-time.After(time.Second):
		}
	})
	return ln.Addr().String(), &attempts
}

func stagePendingReleaseForSystemdTest(t *testing.T, hostID, fromVer, toVer string, binPath, stateDir string, v1Bin, v2Bin []byte) (*updater.Manager, string) {
	t.Helper()
	if err := os.WriteFile(binPath, v1Bin, 0o755); err != nil {
		t.Fatalf("write v1 binary: %v", err)
	}
	sum := sha256.Sum256(v2Bin)
	v2SHA := hex.EncodeToString(sum[:])
	relSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(v2Bin)
	}))
	t.Cleanup(relSrv.Close)
	mgr, err := updater.NewManager(updater.Config{
		HostID:         hostID,
		CurrentVersion: fromVer,
		BinaryPath:     binPath,
		StateDir:       filepath.Join(stateDir, "updater"),
	}, nil)
	if err != nil {
		t.Fatalf("updater.NewManager: %v", err)
	}
	if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-" + toVer,
		TargetVersion:        toVer,
		Component:            updater.ComponentAgent,
		PresignedDownloadUrl: relSrv.URL,
		Sha256:               v2SHA,
		HealthWindowSeconds:  30,
	}); err != nil {
		t.Fatalf("ApplyRelease staging pending state: %v", err)
	}
	return mgr, v2SHA
}

// TestSystemdStartupHealthRetriesTransientFailureAndPromotes proves the systemd
// mode startup health check backs off and retries a single transient failure
// instead of rolling back the candidate immediately.
func TestSystemdStartupHealthRetriesTransientFailureAndPromotes(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelCP()
	cp, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "cp-sys-health"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cp.Close()
	if err := cp.EnsureTopology(cpCtx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}
	evStream, err := cp.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	relCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_rel_sys_health",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.HostReleaseEventSubject("host-sys-health"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer(release): %v", err)
	}

	stateDir := t.TempDir()
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("known-good-v1")
	v2Bin := []byte("candidate-v2")
	mgr, _ := stagePendingReleaseForSystemdTest(t, "host-sys-health", "2.0.0", "2.1.0", binPath, stateDir, v1Bin, v2Bin)

	adbAddr, adbAttempts := startFlakyADBServer(t, 1)

	daemonCtx, cancelDaemon := context.WithCancel(context.Background())
	defer cancelDaemon()
	readyCh := make(chan struct{})
	daemonDone := make(chan error, 1)
	cfg := Config{
		HostID:               "host-sys-health",
		AgentInstanceID:      "host-sys-health-v2",
		AgentVersion:         "2.1.0",
		NATSURL:              natsURL,
		NATSStreamMaxBytes:   64 * 1024 * 1024,
		ReadOnlyTopology:     true,
		BinaryPath:           binPath,
		ADBAddr:              adbAddr,
		RequireADBHealth:     true,
		StateDir:             stateDir,
		ScriptsRoot:          filepath.Join(stateDir, "scripts"),
		FlashKLaneLimit:      2,
		HeartbeatInterval:    5 * time.Second,
		CapabilitiesInterval: 5 * time.Second,
		HealthTimeout:        5 * time.Second,
		ShutdownGrace:        2 * time.Second,
	}
	go func() {
		daemonDone <- RunWithOptions(daemonCtx, cfg, nil, RuntimeOptions{
			Executor: daemonTestExecutor{},
			OnReady:  func() { close(readyCh) },
		})
	}()

	select {
	case <-readyCh:
	case err := <-daemonDone:
		t.Fatalf("transient startup health failure was not retried (daemon exited err=%v, adbAttempts=%d)", err, adbAttempts.Load())
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not become ready within retry window")
	}
	if adbAttempts.Load() < 2 {
		t.Fatalf("expected at least 2 startup health attempts after transient failure, got %d", adbAttempts.Load())
	}
	if pending, err := mgr.StateStore().LoadPendingRelease(); err != nil || pending != nil {
		t.Fatalf("pending_release.json should be cleared after promotion: pending=%+v err=%v", pending, err)
	}
	promoMsg, err := relCons.Next(jetstream.FetchMaxWait(3 * time.Second))
	if err != nil {
		t.Fatalf("expected promoted AgentReleaseResult on STP_EVENTS: %v", err)
	}
	_ = promoMsg.Ack()
	var promoEnv agentv2.Envelope
	if err := proto.Unmarshal(promoMsg.Data(), &promoEnv); err != nil {
		t.Fatalf("unmarshal promotion result: %v", err)
	}
	promo := promoEnv.GetAgentReleaseResult()
	if promo == nil || promo.GetRolledBack() || promo.GetCurrentVersion() != "2.1.0" || promo.GetDetail() != "promoted" {
		t.Fatalf("expected promoted AgentReleaseResult for 2.1.0, got %+v", promo)
	}
	gotBin, _ := os.ReadFile(binPath)
	if !bytes.Equal(gotBin, v2Bin) {
		t.Fatalf("candidate binary should remain installed after promotion")
	}

	cancelDaemon()
	select {
	case err := <-daemonDone:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("daemon shutdown err=%v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not shut down")
	}
}

// TestSystemdStartupHealthExhaustionRollsBackAfterRetries proves retries are
// bounded by the health window and exhaustion still triggers rollback + result.
func TestSystemdStartupHealthExhaustionRollsBackAfterRetries(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelCP()
	cp, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "cp-sys-health-fail"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cp.Close()
	if err := cp.EnsureTopology(cpCtx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	stateDir := t.TempDir()
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("known-good-v1")
	v2Bin := []byte("candidate-v2")
	mgr, _ := stagePendingReleaseForSystemdTest(t, "host-sys-health-fail", "2.0.0", "2.1.0", binPath, stateDir, v1Bin, v2Bin)

	adbAddr, adbAttempts := startFlakyADBServer(t, 1_000_000)
	ctx, cancel := context.WithTimeout(context.Background(), 1200*time.Millisecond)
	defer cancel()
	err = RunWithOptions(ctx, Config{
		HostID:             "host-sys-health-fail",
		AgentInstanceID:    "host-sys-health-fail-v2",
		AgentVersion:       "2.1.0",
		NATSURL:            natsURL,
		NATSStreamMaxBytes: 64 * 1024 * 1024,
		ReadOnlyTopology:   true,
		BinaryPath:         binPath,
		ADBAddr:            adbAddr,
		RequireADBHealth:   true,
		StateDir:           stateDir,
		ScriptsRoot:        filepath.Join(stateDir, "scripts"),
		FlashKLaneLimit:    2,
		HealthTimeout:      5 * time.Second,
		ShutdownGrace:      2 * time.Second,
	}, nil, RuntimeOptions{Executor: daemonTestExecutor{}})
	if !errors.Is(err, updater.ErrRolledBack) {
		t.Fatalf("expected ErrRolledBack after health window exhaustion, got %v", err)
	}
	if adbAttempts.Load() < 2 {
		t.Fatalf("expected bounded retry attempts before exhaustion, got %d", adbAttempts.Load())
	}
	restored, _ := os.ReadFile(binPath)
	if !bytes.Equal(restored, v1Bin) {
		t.Fatalf("rollback did not restore known-good v1 binary")
	}
	if pending, _ := mgr.StateStore().LoadPendingRelease(); pending != nil {
		t.Fatalf("pending_release.json still present after rollback")
	}
	rec, _ := mgr.StateStore().LoadPendingResult()
	if rec == nil || !rec.RolledBack || rec.CurrentVersion != "2.0.0" {
		t.Fatalf("expected RolledBack=true result for 2.0.0, got %+v", rec)
	}
}

// TestSystemdConfigValidateFailureRollsBackPendingRelease proves updater
// initialization is chained ahead of cfg.Validate() so early in-process startup
// failures still roll back a pending candidate (both RunWithOptions and runCLI).
func TestSystemdConfigValidateFailureRollsBackPendingRelease(t *testing.T) {
	stateDir := t.TempDir()
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("known-good-v1")
	v2Bin := []byte("candidate-v2")
	mgr, _ := stagePendingReleaseForSystemdTest(t, "host-cfg-rb", "2.0.0", "2.1.0", binPath, stateDir, v1Bin, v2Bin)

	// 1. Direct RunWithOptions entry with missing NATS URL (cfg.Validate failure).
	err := RunWithOptions(context.Background(), Config{
		HostID:       "host-cfg-rb",
		AgentVersion: "2.1.0",
		BinaryPath:   binPath,
		StateDir:     stateDir,
	}, nil, RuntimeOptions{})
	if err == nil || !strings.Contains(err.Error(), "STP_NATS_URL") {
		t.Fatalf("expected config validation error for empty NATSURL, got %v", err)
	}
	restored, _ := os.ReadFile(binPath)
	if !bytes.Equal(restored, v1Bin) {
		t.Fatalf("config validation failure did not roll back pending candidate binary")
	}
	if pending, _ := mgr.StateStore().LoadPendingRelease(); pending != nil {
		t.Fatalf("pending_release.json still present after config validation rollback")
	}
	rec, _ := mgr.StateStore().LoadPendingResult()
	if rec == nil || !rec.RolledBack || rec.CurrentVersion != "2.0.0" {
		t.Fatalf("expected RolledBack=true after config validation failure, got %+v", rec)
	}

	// 2. CLI path (runCLI) keeps exit code 2 while also rolling back the pending candidate.
	if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-cli-cfg",
		TargetVersion:        "2.1.0",
		Component:            updater.ComponentAgent,
		PresignedDownloadUrl: mustStageReleaseServer(t, v2Bin),
		Sha256:               sha256Hex(v2Bin),
		HealthWindowSeconds:  30,
	}); err != nil {
		t.Fatalf("re-stage pending release: %v", err)
	}
	env := map[string]string{
		"STP_HOST_ID":                "host-cfg-rb",
		"STP_AGENT_VERSION":          "2.1.0",
		"STP_BINARY_PATH":            binPath,
		"STP_STATE_DIR":              stateDir,
		"STP_NATS_READONLY_TOPOLOGY": "true",
	}
	var out, errBuf bytes.Buffer
	code := runCLI([]string{}, func(k string) string { return env[k] }, &out, &errBuf)
	if code != 2 {
		t.Fatalf("runCLI config validation exit code = %d, want 2 (stderr=%s)", code, errBuf.String())
	}
	restored, _ = os.ReadFile(binPath)
	if !bytes.Equal(restored, v1Bin) {
		t.Fatalf("runCLI config validation failure did not roll back pending candidate binary")
	}
	if pending, _ := mgr.StateStore().LoadPendingRelease(); pending != nil {
		t.Fatalf("pending_release.json still present after runCLI config validation rollback")
	}
}

func sha256Hex(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func mustStageReleaseServer(t *testing.T, payload []byte) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(payload)
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

// TestConfigVersionPrecedenceAlignsWithDefaultDevBuild proves release builds
// ignore residual host STP_AGENT_VERSION while dev builds ("dev" / "*-dev")
// keep the existing env override behavior.
func TestConfigVersionPrecedenceAlignsWithDefaultDevBuild(t *testing.T) {
	oldVersion := Version
	defer func() { Version = oldVersion }()

	env := map[string]string{
		"STP_HOST_ID":       "host-ver",
		"STP_NATS_URL":      "nats://127.0.0.1:4222",
		"STP_AGENT_VERSION": "stale-dotenv-9.9.9",
	}
	cases := []struct {
		name    string
		version string
		want    string
	}{
		{"release version overrides stale env", "2.1.0", "2.1.0"},
		{"release rc version overrides stale env", "2.1.0-rc1", "2.1.0-rc1"},
		{"default dev build keeps env override", "2.0.0-dev", "stale-dotenv-9.9.9"},
		{"bare dev build keeps env override", "dev", "stale-dotenv-9.9.9"},
	}
	for _, tc := range cases {
		Version = tc.version
		cfg, err := ParseConfig(nil, func(k string) string { return env[k] }, &bytes.Buffer{})
		if err != nil {
			t.Fatalf("%s: ParseConfig: %v", tc.name, err)
		}
		if cfg.AgentVersion != tc.want {
			t.Fatalf("%s: AgentVersion(Version=%q) = %q, want %q", tc.name, tc.version, cfg.AgentVersion, tc.want)
		}
	}

	Version = "2.0.0-dev"
	cfg, err := ParseConfig(nil, func(k string) string {
		switch k {
		case "STP_HOST_ID":
			return "host-ver"
		case "STP_NATS_URL":
			return "nats://127.0.0.1:4222"
		default:
			return ""
		}
	}, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(default dev): %v", err)
	}
	if cfg.AgentVersion != "2.0.0-dev" {
		t.Fatalf("default dev AgentVersion = %q, want 2.0.0-dev", cfg.AgentVersion)
	}
}
