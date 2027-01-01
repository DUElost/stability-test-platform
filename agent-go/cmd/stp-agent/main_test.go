package main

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
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/logfunnel"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/objstore"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/DUElost/stability-test-platform/agent-go/internal/updater"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func startEmbeddedNATSForDaemon(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen free port: %v", err)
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
		t.Fatalf("embedded NATS did not become ready")
	}
	t.Cleanup(func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	})
	return fmt.Sprintf("nats://127.0.0.1:%d", port)
}

func TestConfigParsingValidationAndRedaction(t *testing.T) {
	env := map[string]string{
		"STP_HOST_ID":            "host-cfg-01",
		"STP_NATS_URL":           "nats://agent:supersecret@198.51.100.10:4222",
		"STP_FLASH_K_LANE_LIMIT": "4",
		"STP_VBUS_SLOT_COUNT":    "12",
		"STP_STATE_DIR":          "/tmp/stp-agent-test-state",
	}
	cfg, err := ParseConfig(nil, func(k string) string { return env[k] }, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig: %v", err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("Validate: %v", err)
	}
	if cfg.FlashKLaneLimit != 4 || cfg.VBUSSlotCount != 12 {
		t.Fatalf("unexpected lane/slot values: %+v", cfg)
	}
	// Overflow / negative uint32 env values must safely fall back to 0 without narrowing truncation.
	badEnv := map[string]string{
		"STP_HOST_ID":         "host-cfg-01",
		"STP_NATS_URL":        "nats://198.51.100.10:4222",
		"STP_VBUS_SLOT_COUNT": "9999999999999999",
	}
	badCfg, err := ParseConfig(nil, func(k string) string { return badEnv[k] }, &bytes.Buffer{})
	if err != nil {
		t.Fatalf("ParseConfig(overflow): %v", err)
	}
	if badCfg.VBUSSlotCount != 0 {
		t.Fatalf("expected overflow VBUSSlotCount=0 fallback, got %d", badCfg.VBUSSlotCount)
	}
	summary := cfg.RedactedSummary()
	if strings.Contains(summary, "supersecret") {
		t.Fatalf("RedactedSummary leaked NATS password: %s", summary)
	}

	var out, errBuf bytes.Buffer
	if code := runCLI([]string{"--version"}, func(string) string { return "" }, &out, &errBuf); code != 0 {
		t.Fatalf("--version exit code=%d stderr=%s", code, errBuf.String())
	}
	if !strings.Contains(out.String(), "stp-agent ") {
		t.Fatalf("unexpected --version output: %q", out.String())
	}
}

type daemonTestExecutor struct{}

func (daemonTestExecutor) Execute(_ context.Context, sctx engine.StepContext) (engine.StepResult, error) {
	switch sctx.Stage {
	case agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH:
		return engine.StepResult{ExitCode: 0, ActivePID: 2026, LaunchVerified: true}, nil
	case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM:
		return engine.StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "daemon_readback_clear"}, nil
	default:
		return engine.StepResult{ExitCode: 0}, nil
	}
}

func TestDaemonHealthCheckAndFullLifecycleWithCrashRecoveryReplay(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	stateDir := t.TempDir()
	scriptsRoot := filepath.Join(stateDir, "scripts")
	if err := os.MkdirAll(filepath.Join(scriptsRoot, "monkey_launch", "1.0.0"), 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	if err := os.WriteFile(filepath.Join(scriptsRoot, "monkey_launch", "1.0.0", "run.py"), []byte("print('ok')\n"), 0o644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	// 1. Verify --health-check CLI succeeds against embedded NATS.
	var hcOut, hcErr bytes.Buffer
	code := runCLI(
		[]string{"--health-check", "--host-id", "host-daemon-01", "--nats-url", natsURL},
		func(k string) string {
			if k == "STP_NATS_STREAM_MAX_BYTES" {
				return "67108864"
			}
			return ""
		},
		&hcOut,
		&hcErr,
	)
	if code != 0 {
		t.Fatalf("--health-check failed code=%d stderr=%s stdout=%s", code, hcErr.String(), hcOut.String())
	}
	var hcRep HealthReport
	if err := json.Unmarshal(hcOut.Bytes(), &hcRep); err != nil || !hcRep.OK || !hcRep.NATSOK {
		t.Fatalf("unexpected health report: %+v (err=%v)", hcRep, err)
	}

	// 2. Pre-seed an unacknowledged completion report on disk to simulate crash recovery.
	preStore, err := outbox.Open(filepath.Join(stateDir, "outbox"))
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	recoveredReport := &agentv2.JobCompletionReport{
		CompletionId:      "comp-777-e1-l9",
		PlanRunId:         77,
		RootPlanRunId:     77,
		JobId:             777,
		HostId:            "host-daemon-01",
		DeviceSerial:      "REC-SER-01",
		ExecutionEpoch:    1,
		LeaseFencingToken: 9,
		TerminalStatus:    agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED,
		TerminationReason: "prior_crash",
		TeardownStatus:    "clean",
	}
	if _, err := preStore.Enqueue(recoveredReport); err != nil {
		t.Fatalf("preStore.Enqueue: %v", err)
	}

	// 3. Start full daemon with custom fast executor.
	daemonCtx, cancelDaemon := context.WithCancel(context.Background())
	defer cancelDaemon()
	readyCh := make(chan struct{})
	daemonDone := make(chan error, 1)

	cfg := Config{
		HostID:               "host-daemon-01",
		AgentInstanceID:      "host-daemon-01-test",
		AgentVersion:         "2.0.0-test",
		NATSURL:              natsURL,
		NATSStreamMaxBytes:   64 * 1024 * 1024,
		ADBAddr:              "127.0.0.1:1", // unreachable ADB must NOT crash telemetry/engine
		StateDir:             stateDir,
		ScriptsRoot:          scriptsRoot,
		FlashKLaneLimit:      2,
		HeartbeatInterval:    200 * time.Millisecond,
		CapabilitiesInterval: 200 * time.Millisecond,
		ShutdownGrace:        3 * time.Second,
	}
	go func() {
		daemonDone <- RunWithOptions(daemonCtx, cfg, nil, RuntimeOptions{
			Executor: daemonTestExecutor{},
			OnReady:  func() { close(readyCh) },
		})
	}()
	select {
	case <-readyCh:
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not become ready")
	}

	// Control plane test client.
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "control-plane"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cpClient.Close()

	// 4. Verify host_capabilities KV was published with scanned script package + v2_six_stage capability.
	var caps *agentv2.HostCapabilitiesSnapshot
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		caps, err = cpClient.GetHostCapabilities(cpCtx, "host-daemon-01")
		if err == nil && caps != nil {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if caps == nil || caps.GetAgentVersion() != "2.0.0-test" || len(caps.GetInstalledPackages()) != 1 {
		t.Fatalf("unexpected host_capabilities KV: %+v (err=%v)", caps, err)
	}

	// 5. Verify crash-recovered completion report for job 777 was replayed to STP_EVENTS and ACK clears disk.
	evStream, err := cpClient.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	recCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_rec_777",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(777, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer(777): %v", err)
	}
	recMsg, err := recCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("did not receive crash-recovered completion report for job 777: %v", err)
	}
	_ = recMsg.Ack()

	// Send JobCompletionAck for job 777.
	_, err = cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-daemon-01", "ack"), "ack-777", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      "comp-777-e1-l9",
				JobId:             777,
				ExecutionEpoch:    1,
				LeaseFencingToken: 9,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			},
		},
	})
	if err != nil {
		t.Fatalf("publish ack-777: %v", err)
	}

	// 6. Dispatch a brand new job 888 via STP_COMMANDS -> expect completion -> ACK -> zero outbox files!
	_, err = cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-daemon-01", "dispatch"), "disp-888", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_StageDispatch{
			StageDispatch: &agentv2.StageDispatchCommand{
				CommandId:         "disp-888",
				PlanRunId:         88,
				RootPlanRunId:     88,
				JobId:             888,
				HostId:            "host-daemon-01",
				DeviceSerial:      "LIVE-SER-01",
				ExecutionEpoch:    1,
				LeaseFencingToken: 44,
				SpecialtyKey:      "monkey",
				Steps: []*agentv2.StageStepSpec{
					{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
					{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("publish disp-888: %v", err)
	}

	liveCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_live_888",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(888, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer(888): %v", err)
	}
	liveMsg, err := liveCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("did not receive completion for live job 888: %v", err)
	}
	_ = liveMsg.Ack()

	var liveEnv agentv2.Envelope
	if err := proto.Unmarshal(liveMsg.Data(), &liveEnv); err != nil {
		t.Fatalf("unmarshal live completion: %v", err)
	}
	liveRep := liveEnv.GetJobCompletionReport()
	if liveRep == nil || liveRep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("unexpected live job 888 report: %+v", liveRep)
	}

	_, err = cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-daemon-01", "ack"), "ack-888", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      liveRep.GetCompletionId(),
				JobId:             888,
				ExecutionEpoch:    1,
				LeaseFencingToken: 44,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			},
		},
	})
	if err != nil {
		t.Fatalf("publish ack-888: %v", err)
	}

	// Verify both disk outbox files are removed!
	outboxDir := filepath.Join(stateDir, "outbox")
	deadline = time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		entries, _ := os.ReadDir(outboxDir)
		pbCount := 0
		for _, e := range entries {
			if strings.HasSuffix(e.Name(), ".pb") {
				pbCount++
			}
		}
		if pbCount == 0 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	entries, _ := os.ReadDir(outboxDir)
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), ".pb") {
			t.Fatalf("expected all outbox .pb files settled, still found %s", e.Name())
		}
	}

	// 7. Clean daemon shutdown on ctx cancel.
	cancelDaemon()
	select {
	case err := <-daemonDone:
		if err != nil && err != context.Canceled {
			t.Fatalf("daemon exited with unexpected error: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not shut down within 5s")
	}
}

func TestCommandHandlerAcksStaleEpochDispatchInsteadOfNak(t *testing.T) {
	obStore, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	natsURL := startEmbeddedNATSForDaemon(t)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	nc, err := natsclient.Connect(ctx, natsclient.Config{URL: natsURL, HostID: "host-r3-cmd"})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer nc.Close()
	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}
	obDisp, err := outbox.NewDispatcher(obStore, nc, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}

	gate := make(chan struct{})
	started := make(chan struct{})
	engMgr, err := engine.NewManager(
		engine.ManagerConfig{HostID: "host-r3-cmd"},
		blockExecutor{started: started, gate: gate},
		nc,
		obDisp,
		nil,
		obStore,
	)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	handler := buildCommandHandler(engMgr, obStore, nil, nil, nil, nil, nil, nil, func(string, ...any) {})
	activeCmd := &agentv2.StageDispatchCommand{
		CommandId: "r3-e2", PlanRunId: 1, RootPlanRunId: 1, JobId: 7777, HostId: "host-r3-cmd", DeviceSerial: "D-R3",
		ExecutionEpoch: 2, LeaseFencingToken: 10,
		Steps: []*agentv2.StageStepSpec{
			{StepId: "wait", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, ActionKind: agentv2.ActionKind_ACTION_KIND_BUILTIN, ActionName: "noop"},
		},
	}
	out1 := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_StageDispatch{StageDispatch: activeCmd}},
	})
	if out1.Disposition != natsclient.CommandAck {
		t.Fatalf("initial dispatch disposition = %v, want CommandAck", out1.Disposition)
	}
	<-started

	// Stale epoch=1 dispatch while job 7777 is active at epoch=2 MUST be ACKed (discarded), NEVER NAKed.
	staleCmd := proto.Clone(activeCmd).(*agentv2.StageDispatchCommand)
	staleCmd.CommandId = "r3-e1"
	staleCmd.ExecutionEpoch = 1
	outStale := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_StageDispatch{StageDispatch: staleCmd}},
	})
	if outStale.Disposition != natsclient.CommandAck {
		t.Fatalf("R3 regression: stale epoch dispatch got disposition %v, want CommandAck (never CommandNak)", outStale.Disposition)
	}

	close(gate)
	engMgr.Wait()
}

type blockExecutor struct {
	started chan struct{}
	gate    chan struct{}
}

func (b blockExecutor) Execute(_ context.Context, _ engine.StepContext) (engine.StepResult, error) {
	close(b.started)
	<-b.gate
	return engine.StepResult{ExitCode: 0}, nil
}

func TestReadOnlyTopologyHealthCheckFailsClosedOnEmptyNATS(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	boundedEnv := func(k string) string {
		// Keep stream quota well within embedded NATS storage so non-readonly
		// EnsureTopology would succeed if the readonly guard were removed (R5).
		if k == "STP_NATS_STREAM_MAX_BYTES" {
			return "67108864"
		}
		return ""
	}

	// 1. --readonly-topology MUST fail on unprovisioned broker with explicit readonly error AND zero mutations.
	var outBuf, errBuf bytes.Buffer
	code := runCLI(
		[]string{"--health-check", "--readonly-topology", "--host-id", "host-ro-cli", "--nats-url", natsURL},
		boundedEnv,
		&outBuf,
		&errBuf,
	)
	if code == 0 {
		t.Fatalf("expected --health-check --readonly-topology to fail on empty NATS, stdout=%s", outBuf.String())
	}
	var failRep HealthReport
	if err := json.Unmarshal(outBuf.Bytes(), &failRep); err != nil {
		t.Fatalf("unmarshal failure HealthReport: %v (stdout=%s)", err, outBuf.String())
	}
	if failRep.OK || !strings.Contains(failRep.Error, "read-only topology verification failed") || !strings.Contains(errBuf.String(), "read-only topology verification failed") {
		t.Fatalf("R5 regression: expected explicit read-only topology failure, got report=%+v stderr=%q", failRep, errBuf.String())
	}

	// Verify empty broker still has ZERO streams and ZERO KV buckets created!
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cp, err := natsclient.Connect(ctx, natsclient.Config{URL: natsURL, HostID: "cp"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cp.Close()
	if _, err := cp.JetStream().Stream(ctx, natsclient.StreamEvents); !errors.Is(err, jetstream.ErrStreamNotFound) {
		t.Fatalf("R5 regression: --readonly-topology mutated broker StreamEvents: err=%v", err)
	}
	if _, err := cp.JetStream().KeyValue(ctx, natsclient.KVHostCapabilities); !errors.Is(err, jetstream.ErrBucketNotFound) {
		t.Fatalf("R5 regression: --readonly-topology mutated broker KVHostCapabilities: err=%v", err)
	}

	// 2. Provision topology as control plane, then --readonly-topology MUST succeed.
	if err := cp.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 32 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	outBuf.Reset()
	errBuf.Reset()
	code = runCLI(
		[]string{"--health-check", "--readonly-topology", "--host-id", "host-ro-cli", "--nats-url", natsURL},
		boundedEnv,
		&outBuf,
		&errBuf,
	)
	if code != 0 {
		t.Fatalf("expected --health-check --readonly-topology to pass after provisioning, code=%d stderr=%s", code, errBuf.String())
	}
}

type fakePkgDownloader struct {
	tarballs map[string][]byte
}

func (f fakePkgDownloader) DownloadFile(
	_ context.Context,
	role objstore.ObjectRole,
	objectKey string,
	destPath string,
	expectedSHA256 string,
) (objstore.TransferResult, error) {
	if role != objstore.RoleTool {
		return objstore.TransferResult{}, fmt.Errorf("unexpected role %q", role)
	}
	raw, ok := f.tarballs[objectKey]
	if !ok {
		return objstore.TransferResult{}, fmt.Errorf("missing object %q", objectKey)
	}
	sum := sha256.Sum256(raw)
	gotHex := hex.EncodeToString(sum[:])
	if expectedSHA256 != "" && gotHex != strings.ToLower(expectedSHA256) {
		return objstore.TransferResult{}, objstore.ErrChecksumMismatch
	}
	if err := os.WriteFile(destPath, raw, 0o600); err != nil {
		return objstore.TransferResult{}, err
	}
	return objstore.TransferResult{SHA256Hex: gotHex, Bytes: int64(len(raw))}, nil
}

func makeTestTarGz(t *testing.T, files map[string]string) ([]byte, string) {
	t.Helper()
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gz)
	for name, body := range files {
		if err := tw.WriteHeader(&tar.Header{
			Name:     name,
			Mode:     0o755,
			Size:     int64(len(body)),
			Typeflag: tar.TypeReg,
		}); err != nil {
			t.Fatalf("WriteHeader: %v", err)
		}
		if _, err := tw.Write([]byte(body)); err != nil {
			t.Fatalf("Write: %v", err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatalf("tar Close: %v", err)
	}
	if err := gz.Close(); err != nil {
		t.Fatalf("gzip Close: %v", err)
	}
	raw := buf.Bytes()
	sum := sha256.Sum256(raw)
	return raw, hex.EncodeToString(sum[:])
}

func TestDaemonSyncPackagesUpdatesCapabilitiesKVAndReleaseNoticeTriggersGracefulRestart(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	stateDir := t.TempDir()
	scriptsRoot := filepath.Join(stateDir, "scripts")
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("stp-agent-binary-v2.0.0")
	v2Bin := []byte("stp-agent-binary-v2.1.0")
	v2Sum := sha256.Sum256(v2Bin)
	v2SHA := hex.EncodeToString(v2Sum[:])
	if err := os.WriteFile(binPath, v1Bin, 0o755); err != nil {
		t.Fatalf("WriteFile v1 bin: %v", err)
	}

	pkgBytes, pkgSHA := makeTestTarGz(t, map[string]string{"run.py": "print('synced')\n"})
	pkgDL := fakePkgDownloader{
		tarballs: map[string][]byte{
			"tools/packages/flash_firmware/1.4.2.tar.gz": pkgBytes,
		},
	}

	relSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/stp-agent-2.1.0" {
			_, _ = w.Write(v2Bin)
			return
		}
		http.NotFound(w, r)
	}))
	defer relSrv.Close()

	// Control plane provisions topology first so daemon can run with ReadOnlyTopology=true!
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "control-plane"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cpClient.Close()
	if err := cpClient.EnsureTopology(cpCtx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	daemonCtx, cancelDaemon := context.WithCancel(context.Background())
	defer cancelDaemon()
	readyCh := make(chan struct{})
	daemonDone := make(chan error, 1)

	cfg := Config{
		HostID:               "host-u4a-01",
		AgentInstanceID:      "host-u4a-01-v1",
		AgentVersion:         "2.0.0",
		NATSURL:              natsURL,
		ReadOnlyTopology:     true,
		BinaryPath:           binPath,
		ADBAddr:              "127.0.0.1:1",
		StateDir:             stateDir,
		ScriptsRoot:          scriptsRoot,
		FlashKLaneLimit:      2,
		HeartbeatInterval:    500 * time.Millisecond,
		CapabilitiesInterval: 10 * time.Second, // long interval proves sync_packages triggers IMMEDIATE KV refresh!
		HealthTimeout:        5 * time.Second,
		ShutdownGrace:        3 * time.Second,
		DurableConsumer:      "test_u4a_cmd_ackfloor",
	}
	go func() {
		daemonDone <- RunWithOptions(daemonCtx, cfg, nil, RuntimeOptions{
			Executor:          daemonTestExecutor{},
			PackageDownloader: pkgDL,
			OnReady:           func() { close(readyCh) },
		})
	}()
	select {
	case <-readyCh:
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon v2.0.0 did not become ready")
	}

	// 1. Send control-plane JSON sync_packages command -> expect immediate host_capabilities KV refresh with exact pkgSHA!
	syncJSON := []byte(`{"command":"sync_packages","emitted_at_unix_ms":1796862500000,"host_id":"host-u4a-01","packages":[{"name":"flash_firmware","version":"1.4.2","expected_sha256":"` + pkgSHA + `","actual_sha256":null}],"plan_run_id":404}`)
	if _, err := cpClient.JetStream().Publish(cpCtx, natsclient.HostCommandSubject("host-u4a-01", "sync_packages"), syncJSON, jetstream.WithMsgID("sync-u4a-1")); err != nil {
		t.Fatalf("publish sync_packages: %v", err)
	}

	var matchedPkg bool
	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		caps, err := cpClient.GetHostCapabilities(cpCtx, "host-u4a-01")
		if err == nil && caps != nil {
			for _, p := range caps.GetInstalledPackages() {
				if p.GetName() == "flash_firmware" && p.GetVersion() == "1.4.2" && p.GetSha256() == pkgSHA {
					matchedPkg = true
					break
				}
			}
			if matchedPkg {
				break
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	if !matchedPkg {
		t.Fatalf("host_capabilities KV did not reflect synced flash_firmware@1.4.2 with exact .stp-verified sha256=%s", pkgSHA)
	}

	// Listen for AgentReleaseResult events on STP_EVENTS.
	evStream, err := cpClient.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	relCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_rel_u4a",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.HostReleaseEventSubject("host-u4a-01"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}

	// 2. Send forbidden stp-agent-priv AgentReleaseNotice -> daemon rejects fail-closed and stays running!
	_, err = cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-u4a-01", "release"), "rel-priv-u4a", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_AgentReleaseNotice{
			AgentReleaseNotice: &agentv2.AgentReleaseNotice{
				ReleaseId:            "rel-priv-u4a",
				TargetVersion:        "2.1.0",
				Component:            "stp-agent-priv",
				PresignedDownloadUrl: relSrv.URL + "/stp-agent-2.1.0",
				Sha256:               v2SHA,
			},
		},
	})
	if err != nil {
		t.Fatalf("publish forbidden release: %v", err)
	}
	rejMsg, err := relCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("expected rejection AgentReleaseResult on STP_EVENTS: %v", err)
	}
	_ = rejMsg.Ack()
	var rejEnv agentv2.Envelope
	if err := proto.Unmarshal(rejMsg.Data(), &rejEnv); err != nil {
		t.Fatalf("unmarshal rejection: %v", err)
	}
	if rejEnv.GetAgentReleaseResult().GetCurrentVersion() != "2.0.0" || !strings.Contains(rejEnv.GetAgentReleaseResult().GetDetail(), "rejected") {
		t.Fatalf("unexpected rejection AgentReleaseResult: %+v", rejEnv.GetAgentReleaseResult())
	}

	// 3. Send valid stp-agent 2.1.0 AgentReleaseNotice -> daemon swaps binary and exits with ErrRestartForUpdate!
	_, err = cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-u4a-01", "release"), "rel-2.1.0-u4a", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_AgentReleaseNotice{
			AgentReleaseNotice: &agentv2.AgentReleaseNotice{
				ReleaseId:            "rel-2.1.0-u4a",
				TargetVersion:        "2.1.0",
				Component:            "stp-agent",
				PresignedDownloadUrl: relSrv.URL + "/stp-agent-2.1.0",
				Sha256:               v2SHA,
				HealthWindowSeconds:  30,
			},
		},
	})
	if err != nil {
		t.Fatalf("publish valid release: %v", err)
	}
	select {
	case runErr := <-daemonDone:
		if !errors.Is(runErr, ErrRestartForUpdate) {
			t.Fatalf("expected ErrRestartForUpdate after staged release, got %v", runErr)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not exit for staged self-update")
	}

	// The swapped AgentReleaseNotice must have been Ack'd on STP_COMMANDS before
	// the daemon's shutdown canceled the slow worker (never reclassified Nak).
	info := waitConsumerAckFloor(t, cpCtx, cpClient, cfg.DurableConsumer, 3)
	if info.AckFloor.Stream < 3 {
		t.Fatalf("STP_COMMANDS consumer AckFloor=%d after restart, want >=3 (sync_packages + 2 release notices Ack'd)",
			info.AckFloor.Stream)
	}

	gotBin, _ := os.ReadFile(binPath)
	if !bytes.Equal(gotBin, v2Bin) {
		t.Fatalf("expected swapped binary v2.1.0 on disk")
	}

	// 4. Simulate systemd restarting into newly swapped v2.1.0 -> verifies NATS + capabilities KV, promotes & publishes result!
	v2Ctx, cancelV2 := context.WithCancel(context.Background())
	defer cancelV2()
	v2Ready := make(chan struct{})
	v2Done := make(chan error, 1)
	cfgV2 := cfg
	cfgV2.AgentInstanceID = "host-u4a-01-v2"
	cfgV2.AgentVersion = "2.1.0"
	go func() {
		v2Done <- RunWithOptions(v2Ctx, cfgV2, nil, RuntimeOptions{
			Executor:          daemonTestExecutor{},
			PackageDownloader: pkgDL,
			OnReady:           func() { close(v2Ready) },
		})
	}()
	select {
	case <-v2Ready:
	case <-time.After(5 * time.Second):
		t.Fatalf("restarted v2.1.0 daemon did not become ready")
	}

	promoMsg, err := relCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("expected promoted AgentReleaseResult on STP_EVENTS: %v", err)
	}
	_ = promoMsg.Ack()
	var promoEnv agentv2.Envelope
	if err := proto.Unmarshal(promoMsg.Data(), &promoEnv); err != nil {
		t.Fatalf("unmarshal promotion: %v", err)
	}
	promo := promoEnv.GetAgentReleaseResult()
	if promo == nil || promo.GetRolledBack() || promo.GetCurrentVersion() != "2.1.0" || promo.GetDetail() != "promoted" {
		t.Fatalf("unexpected promotion AgentReleaseResult: %+v", promo)
	}

	cancelV2()
	select {
	case err := <-v2Done:
		if err != nil && !errors.Is(err, context.Canceled) {
			t.Fatalf("v2 daemon shutdown err: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("v2 daemon did not stop cleanly")
	}
}

func TestSystemdStartupRollbackOnMidInitFailure(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	stateDir := t.TempDir()
	binDir := t.TempDir()
	binPath := filepath.Join(binDir, "stp-agent")
	v1Bin := []byte("known-good-v1-binary")
	v2Bin := []byte("broken-v2-binary")
	v2Sum := sha256.Sum256(v2Bin)
	if err := os.WriteFile(binPath, v1Bin, 0o755); err != nil {
		t.Fatalf("WriteFile v1: %v", err)
	}
	relSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(v2Bin)
	}))
	defer relSrv.Close()

	// Stage a pending release v2.0.0 -> v2.1.0.
	mgr, err := updater.NewManager(updater.Config{
		HostID:         "host-r4-midinit",
		CurrentVersion: "2.0.0",
		BinaryPath:     binPath,
		StateDir:       filepath.Join(stateDir, "updater"),
	}, nil)
	if err != nil {
		t.Fatalf("updater.NewManager: %v", err)
	}
	if _, err := mgr.ApplyRelease(context.Background(), &agentv2.AgentReleaseNotice{
		ReleaseId:            "rel-r4-midinit",
		TargetVersion:        "2.1.0",
		Component:            updater.ComponentAgent,
		PresignedDownloadUrl: relSrv.URL,
		Sha256:               hex.EncodeToString(v2Sum[:]),
	}); err != nil {
		t.Fatalf("ApplyRelease: %v", err)
	}

	// Boot v2.1.0 in systemd mode with NATS reachable & topology valid, but broken objstore ControlPlaneURL
	// causing a mid-init failure AFTER NATS connect (R4).
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	err = RunWithOptions(ctx, Config{
		HostID:             "host-r4-midinit",
		AgentInstanceID:    "host-r4-midinit-v2",
		AgentVersion:       "2.1.0",
		NATSURL:            natsURL,
		NATSStreamMaxBytes: 32 * 1024 * 1024,
		ControlPlaneURL:    "://invalid-control-plane-url",
		BinaryPath:         binPath,
		ADBAddr:            "127.0.0.1:1",
		StateDir:           stateDir,
		ScriptsRoot:        filepath.Join(stateDir, "scripts"),
		FlashKLaneLimit:    2,
		SupervisedChild:    false,
	}, nil, RuntimeOptions{})
	if err == nil {
		t.Fatalf("expected RunWithOptions to fail on invalid ControlPlaneURL")
	}

	// Verify automatic rollback restored v1 binary, cleared pending_release.json, and persisted RolledBack=true!
	restored, _ := os.ReadFile(binPath)
	if !bytes.Equal(restored, v1Bin) {
		t.Fatalf("R4 regression: mid-init failure did NOT roll back binary to v1")
	}
	if pending, _ := mgr.StateStore().LoadPendingRelease(); pending != nil {
		t.Fatalf("R4 regression: pending_release.json still exists after mid-init rollback: %+v", pending)
	}
	res, _ := mgr.StateStore().LoadPendingResult()
	if res == nil || !res.RolledBack || res.CurrentVersion != "2.0.0" {
		t.Fatalf("R4 regression: expected RolledBack=true result for 2.0.0, got %+v", res)
	}
}

func TestDaemonHandlesRepresentativeUploadGrantEndToEnd(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	stateDir := t.TempDir()
	spoolDir := filepath.Join(stateDir, "evidence_spool")

	// Pre-populate a spooled MTK event directory in SpoolManager.
	preSpool, err := logfunnel.OpenSpool(spoolDir, time.Hour)
	if err != nil {
		t.Fatalf("OpenSpool: %v", err)
	}
	occKey := logfunnel.ComputeOccurrenceKey(agentv2.DevicePlatform_DEVICE_PLATFORM_MTK, "MTK-E2E-01", "/data/aee_exp/db.01.JE", "2026-12-17 10:00:01", "Java (JE)")
	occDir, err := preSpool.OccurrenceDir(4201, occKey)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(occDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(occDir, "ZZ_INTERNAL"), []byte("Java (JE),0,0,0,0,0,0,com.demo.e2e"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := preSpool.Register(logfunnel.SpoolEntry{
		OccurrenceKey: occKey, JobID: 4201, EventDirName: "db.01.JE", LocalDir: occDir,
	}); err != nil {
		t.Fatal(err)
	}

	var uploadedBytes []byte
	var gotSecret string
	s3Srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotSecret = r.Header.Get("X-Agent-Secret")
		var buf bytes.Buffer
		_, _ = buf.ReadFrom(r.Body)
		uploadedBytes = buf.Bytes()
		w.Header().Set("ETag", `"e2e-etag"`)
		w.WriteHeader(http.StatusOK)
	}))
	defer s3Srv.Close()

	daemonCtx, cancelDaemon := context.WithCancel(context.Background())
	defer cancelDaemon()
	readyCh := make(chan struct{})
	daemonDone := make(chan error, 1)

	go func() {
		daemonDone <- RunWithOptions(daemonCtx, Config{
			HostID:               "host-upload-e2e",
			AgentInstanceID:      "host-upload-e2e-1",
			AgentVersion:         "2.0.0-test",
			NATSURL:              natsURL,
			NATSStreamMaxBytes:   64 * 1024 * 1024,
			AgentSecret:          "secret-must-not-leak-to-presign",
			ADBAddr:              "127.0.0.1:1",
			StateDir:             stateDir,
			ScriptsRoot:          filepath.Join(stateDir, "scripts"),
			EvidenceSpoolDir:     spoolDir,
			LogFunnelEnabled:     false, // avoid talking to unreachable ADB during dispatch
			FlashKLaneLimit:      2,
			HeartbeatInterval:    200 * time.Millisecond,
			CapabilitiesInterval: 200 * time.Millisecond,
			ShutdownGrace:        2 * time.Second,
		}, nil, RuntimeOptions{
			Executor: daemonTestExecutor{},
			OnReady:  func() { close(readyCh) },
		})
	}()
	select {
	case <-readyCh:
	case <-time.After(5 * time.Second):
		t.Fatalf("daemon did not become ready")
	}

	cpCtx, cancelCP := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "cp-upload-e2e"})
	if err != nil {
		t.Fatal(err)
	}
	defer cpClient.Close()

	receiptCh := make(chan *agentv2.RepresentativeUploadReceipt, 4)
	sub, err := cpClient.Conn().Subscribe(natsclient.UploadReceiptEventSubject("host-upload-e2e"), func(m *nats.Msg) {
		var env agentv2.Envelope
		if proto.Unmarshal(m.Data, &env) == nil && env.GetRepresentativeUploadReceipt() != nil {
			receiptCh <- env.GetRepresentativeUploadReceipt()
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	_ = cpClient.Conn().Flush()

	grantEnv := &agentv2.Envelope{
		SchemaVersion:   2,
		TraceId:         "grant-e2e-1",
		EmittedAtUnixMs: time.Now().UnixMilli(),
		Payload: &agentv2.Envelope_RepresentativeUploadGrant{
			RepresentativeUploadGrant: &agentv2.RepresentativeUploadGrant{
				GrantId:           "grant-e2e-1",
				OccurrenceKey:     occKey,
				IssueSignature:    "mtk|JE|com.demo.e2e",
				HostId:            "host-upload-e2e",
				DeviceSerial:      "MTK-E2E-01",
				Bucket:            "stp-evidence",
				ObjectKey:         "runs/420/mtk/BUILD1/db.01.JE.tar.zst",
				PresignedPutUrl:   s3Srv.URL + "/stp-evidence/runs/420/mtk/BUILD1/db.01.JE.tar.zst",
				ExpiresAtUnixMs:   time.Now().Add(5 * time.Minute).UnixMilli(),
				MaxBytes:          10 * 1024 * 1024,
				ExecutionEpoch:    1,
				LeaseFencingToken: 88,
			},
		},
	}
	rawGrant, err := proto.Marshal(grantEnv)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := cpClient.JetStream().Publish(cpCtx, natsclient.HostCommandSubject("host-upload-e2e", "upload_grant"), rawGrant); err != nil {
		t.Fatalf("publish upload_grant: %v", err)
	}

	var rec *agentv2.RepresentativeUploadReceipt
	select {
	case rec = <-receiptCh:
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for RepresentativeUploadReceipt")
	}

	cancelDaemon()
	<-daemonDone

	if rec.GetGrantId() != "grant-e2e-1" || rec.GetErrorMessage() != "" || !rec.GetZstdVerified() || rec.GetSizeBytes() == 0 {
		t.Fatalf("unexpected E2E receipt: %+v", rec)
	}
	if gotSecret != "" {
		t.Fatalf("X-Agent-Secret leaked to presigned URL: %q", gotSecret)
	}
	sum := sha256.Sum256(uploadedBytes)
	if hex.EncodeToString(sum[:]) != rec.GetSha256() {
		t.Fatalf("uploaded tar.zst sha mismatch: server=%x receipt=%s", sum, rec.GetSha256())
	}

	// Reload spool from disk and verify remote verification persisted.
	postSpool, err := logfunnel.OpenSpool(spoolDir, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	ent, err := postSpool.Lookup(occKey)
	if err != nil || !ent.VerifiedRemote {
		t.Fatalf("expected persisted VerifiedRemote=true after upload grant, got %+v (err=%v)", ent, err)
	}
}

func TestDaemonStage4CUsesConfiguredUploaderAndNATSForIsolatedProgressE2E(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	stateDir := t.TempDir()
	scriptsRoot := filepath.Join(stateDir, "scripts")
	scriptDir := filepath.Join(scriptsRoot, "custom_e2e_probe", "1.0.0")
	if err := os.MkdirAll(scriptDir, 0o755); err != nil {
		t.Fatal(err)
	}
	script := "#!/bin/sh\nset -eu\n"
	script += "printf \"layer-entries-ok\n\" > \"$STP_CUSTOM_ARTIFACT_DIR/sflist.txt\"\n"
	script += "printf \"partial\" > \"$STP_CUSTOM_ARTIFACT_DIR/half.hprof.tmp\"\n"
	script += "printf \"%s\\n\" \"{\\\"ts_unix_ms\\\":1767225600000,\\\"step_id\\\":\\\"s4c-e2e\\\",\\\"event\\\":\\\"systemui_restarted\\\",\\\"detail\\\":\\\"100->200\\\"}\" >> \"$STP_LOG_DIR/custom_4c_events.jsonl\"\n"
	script += "printf \"%s\" \"{\\\"event\\\":\\\"incomplete_tail\\\"\" >> \"$STP_LOG_DIR/custom_4c_events.jsonl\"\n"
	script += "printf \"%s\\n\" \"__STP_RESULT__:{\\\"success\\\":true,\\\"message\\\":\\\"probe_ok\\\",\\\"metrics\\\":{\\\"decision\\\":\\\"noop\\\"}}\"\n"
	if err := os.WriteFile(filepath.Join(scriptDir, "run.sh"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}

	var mu sync.Mutex
	putBodies := map[string][]byte{}
	putContentTypes := map[string]string{}
	var presignReqs []objstore.PresignUploadRequest
	var completeReqs []objstore.CompleteUploadRequest
	s3SawSecret := false
	completeCh := make(chan string, 16)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/api/v2/artifacts/presign-upload":
			if r.Header.Get("X-Agent-Secret") != "e2e-agent-secret" {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
			var req objstore.PresignUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, "bad json", http.StatusBadRequest)
				return
			}
			mu.Lock()
			presignReqs = append(presignReqs, req)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": objstore.PresignUploadResponse{
					UploadURL:  "http://" + r.Host + "/s3/" + req.ObjectKey,
					Method:     "PUT",
					Bucket:     "stp-custom-artifacts",
					ObjectKey:  req.ObjectKey,
					ExpiresAt:  time.Now().Add(10 * time.Minute).UTC(),
					TTLSeconds: 900,
					MaxBytes:   4 * 1024 * 1024 * 1024,
				},
				"error": nil,
			})
		case strings.HasPrefix(r.URL.Path, "/s3/"):
			if r.Header.Get("X-Agent-Secret") != "" {
				s3SawSecret = true
			}
			body, _ := io.ReadAll(r.Body)
			key := strings.TrimPrefix(r.URL.Path, "/s3/")
			mu.Lock()
			putBodies[key] = body
			putContentTypes[key] = r.Header.Get("Content-Type")
			mu.Unlock()
			w.Header().Set("ETag", "\"e2e-raw-etag\"")
			w.WriteHeader(http.StatusOK)
		case r.URL.Path == "/api/v2/artifacts/complete-upload":
			var req objstore.CompleteUploadRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				http.Error(w, "bad json", http.StatusBadRequest)
				return
			}
			mu.Lock()
			completeReqs = append(completeReqs, req)
			data, ok := putBodies[req.ObjectKey]
			mu.Unlock()
			if !ok || int64(len(data)) != req.ExpectedSizeBytes {
				http.Error(w, "size mismatch", http.StatusConflict)
				return
			}
			sum := sha256.Sum256(data)
			if hex.EncodeToString(sum[:]) != req.ExpectedSHA256 {
				http.Error(w, "sha mismatch", http.StatusConflict)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"data": objstore.CompleteUploadResponse{
					Verified:       true,
					Bucket:         "stp-custom-artifacts",
					ObjectKey:      req.ObjectKey,
					SizeBytes:      int64(len(data)),
					ETag:           "e2e-raw-etag",
					ExpectedSHA256: req.ExpectedSHA256,
					ZstdVerified:   req.ZstdVerified,
					VerifiedAt:     time.Now().UTC(),
				},
				"error": nil,
			})
			select {
			case completeCh <- req.ObjectKey:
			default:
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	daemonCtx, cancelDaemon := context.WithCancel(context.Background())
	defer cancelDaemon()
	readyCh := make(chan struct{})
	daemonDone := make(chan error, 1)
	cfg := Config{
		HostID:               "host-u1-e2e",
		AgentInstanceID:      "host-u1-e2e-1",
		AgentVersion:         "2.0.0-u1",
		NATSURL:              natsURL,
		NATSStreamMaxBytes:   64 * 1024 * 1024,
		AgentSecret:          "e2e-agent-secret",
		ControlPlaneURL:      srv.URL,
		ADBAddr:              "127.0.0.1:1",
		StateDir:             stateDir,
		ScriptsRoot:          scriptsRoot,
		LogFunnelEnabled:     false,
		FlashKLaneLimit:      2,
		HeartbeatInterval:    200 * time.Millisecond,
		CapabilitiesInterval: 200 * time.Millisecond,
		ShutdownGrace:        3 * time.Second,
	}
	go func() {
		daemonDone <- RunWithOptions(daemonCtx, cfg, nil, RuntimeOptions{
			OnReady: func() { close(readyCh) },
		})
	}()
	select {
	case <-readyCh:
	case <-time.After(5 * time.Second):
		t.Fatal("daemon did not become ready")
	}

	cpCtx, cancelCP := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "control-plane-e2e"})
	if err != nil {
		t.Fatal(err)
	}
	defer cpClient.Close()

	evStream, err := cpClient.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	compCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_u1_e2e_complete",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(4321, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}

	dispatch := &agentv2.StageDispatchCommand{
		CommandId:                "cmd-e2e-4c",
		PlanRunId:                321,
		RootPlanRunId:            320,
		JobId:                    4321,
		HostId:                   "host-u1-e2e",
		DeviceSerial:             "SER-U1-E2E-1",
		ExecutionEpoch:           1,
		LeaseFencingToken:        555,
		SpecialtyKey:             "powercycle",
		EffectiveDurationSeconds: 30,
		Steps: []*agentv2.StageStepSpec{
			{
				StepId:          "s4c-e2e",
				Stage:           agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
				ActionKind:      agentv2.ActionKind_ACTION_KIND_SCRIPT,
				ActionName:      "custom_e2e_probe",
				ActionVersion:   "1.0.0",
				IntervalSeconds: 10,
				TimeoutSeconds:  10,
				NonFatal:        true,
			},
		},
	}
	if _, err := cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-u1-e2e", "dispatch"), "disp-e2e-4321", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload:       &agentv2.Envelope_StageDispatch{StageDispatch: dispatch},
	}); err != nil {
		t.Fatalf("publish dispatch: %v", err)
	}

	wantStepKey := engine.SafeCustom4CStepKey("s4c-e2e")
	wantKey := "custom-artifacts/321/jobs/4321/steps/" + wantStepKey + "/sflist.txt"
	var gotCompletedKey string
	select {
	case gotCompletedKey = <-completeCh:
	case <-time.After(8 * time.Second):
		t.Fatal("timed out waiting for 4C raw artifact complete-upload (main.go objClient wiring broken?)")
	}
	if gotCompletedKey != wantKey {
		t.Fatalf("completed object key = %q, want %q", gotCompletedKey, wantKey)
	}

	kv, err := cpClient.JetStream().KeyValue(cpCtx, natsclient.KVJobProgress)
	if err != nil {
		t.Fatalf("KeyValue(job_progress): %v", err)
	}
	var job4cSummary engine.Custom4CJobSummary
	deadline := time.Now().Add(5 * time.Second)
	for {
		entry, getErr := kv.Get(cpCtx, natsclient.JobCustom4CKey(4321))
		if getErr == nil {
			if uErr := json.Unmarshal(entry.Value(), &job4cSummary); uErr == nil && job4cSummary.UploadOK >= 1 && len(job4cSummary.Events) >= 1 {
				break
			}
		}
		if time.Now().After(deadline) {
			t.Fatal("timed out waiting for populated KV job4c.4321 summary")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if job4cSummary.JobID != 4321 || job4cSummary.Steps["s4c-e2e"].StepKey != wantStepKey ||
		job4cSummary.Steps["s4c-e2e"].LastMetrics["decision"] == nil ||
		job4cSummary.Steps["s4c-e2e"].LastMetrics["decision"].(string) != "noop" {
		t.Fatalf("unexpected job4c.4321 summary fields: %+v", job4cSummary)
	}
	for _, ev := range job4cSummary.Events {
		if ev.Event == "incomplete_tail" {
			t.Fatalf("incomplete trailing IPC line leaked into KV events: %+v", ev)
		}
	}
	if job4cSummary.Events[0].Event != "systemui_restarted" || job4cSummary.Events[0].Detail != "100->200" {
		t.Fatalf("expected systemui_restarted event from IPC file: %+v", job4cSummary.Events)
	}

	if _, err := cpClient.PublishEventEnvelope(cpCtx, natsclient.HostCommandSubject("host-u1-e2e", "abort"), "abort-e2e-4321", &agentv2.Envelope{
		SchemaVersion: 2,
		Payload: &agentv2.Envelope_AbortCommand{
			AbortCommand: &agentv2.AbortCommand{
				JobId: 4321, DeviceSerial: "SER-U1-E2E-1", ExecutionEpoch: 1, LeaseFencingToken: 555,
				Force: true, Reason: "e2e_done",
			},
		},
	}); err != nil {
		t.Fatalf("publish abort: %v", err)
	}
	msg, err := compCons.Next(jetstream.FetchMaxWait(6 * time.Second))
	if err != nil {
		t.Fatalf("timed out waiting for JobCompletionReport: %v", err)
	}
	_ = msg.Ack()
	var compEnv agentv2.Envelope
	if err := proto.Unmarshal(msg.Data(), &compEnv); err != nil || compEnv.GetJobCompletionReport() == nil {
		t.Fatalf("invalid completion envelope: %v", err)
	}
	rep := compEnv.GetJobCompletionReport()
	if rep.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_ABORTED {
		t.Fatalf("unexpected terminal status: %v", rep.GetTerminalStatus())
	}

	var metricsTop map[string]json.RawMessage
	if err := json.Unmarshal([]byte(rep.GetMetricsJson()), &metricsTop); err != nil {
		t.Fatalf("metrics_json invalid: %v", err)
	}
	raw4C, ok := metricsTop["custom_4c"]
	if !ok {
		t.Fatalf("JobCompletionReport.metrics_json missing custom_4c: %s", rep.GetMetricsJson())
	}
	var finalSummary engine.Custom4CJobSummary
	if err := json.Unmarshal(raw4C, &finalSummary); err != nil || finalSummary.Ticks < 1 || finalSummary.UploadOK < 1 {
		t.Fatalf("metrics_json.custom_4c invalid or empty: %s err=%v", string(raw4C), err)
	}
	if _, hasTicksCompat := metricsTop["custom_4c_ticks"]; !hasTicksCompat {
		t.Fatal("custom_4c_ticks compatibility key missing")
	}

	mu.Lock()
	defer mu.Unlock()
	if len(putBodies) != 1 || len(presignReqs) != 1 || len(completeReqs) != 1 {
		t.Fatalf("expected exactly 1 uploaded file (sflist.txt only; .tmp and IPC excluded): puts=%d presign=%d complete=%d", len(putBodies), len(presignReqs), len(completeReqs))
	}
	if string(putBodies[wantKey]) != "layer-entries-ok\n" || putContentTypes[wantKey] != "text/plain; charset=utf-8" {
		t.Fatalf("uploaded content/MIME mismatch: body=%q ct=%q", string(putBodies[wantKey]), putContentTypes[wantKey])
	}
	pr := presignReqs[0]
	if pr.Role != objstore.RoleCustomArtifact || pr.PlanRunID == nil || *pr.PlanRunID != 321 || pr.ExpectedSizeBytes != int64(len("layer-entries-ok\n")) {
		t.Fatalf("presign request fields wrong: %+v", pr)
	}
	cr := completeReqs[0]
	if cr.Role != objstore.RoleCustomArtifact || cr.ZstdVerified || cr.PlanRunID == nil || *cr.PlanRunID != 321 || cr.JobID == nil || *cr.JobID != 4321 {
		t.Fatalf("complete request fields wrong: %+v", cr)
	}
	if s3SawSecret {
		t.Fatal("X-Agent-Secret leaked to S3 PUT")
	}

	if jobEntry, getErr := kv.Get(cpCtx, natsclient.JobProgressKey(4321)); getErr == nil {
		var pe agentv2.StageProgressEvent
		if err := proto.Unmarshal(jobEntry.Value(), &pe); err == nil && pe.GetStage() == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
			t.Fatalf("KV job.4321 contains 4C stage progress: %+v", &pe)
		}
	}

	cancelDaemon()
	select {
	case <-daemonDone:
	case <-time.After(6 * time.Second):
		t.Fatal("daemon did not exit within shutdown grace")
	}
}
