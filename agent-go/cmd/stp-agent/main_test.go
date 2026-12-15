package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	natsserver "github.com/nats-io/nats-server/v2/server"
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

	handler := buildCommandHandler(engMgr, obStore, func(string, ...any) {})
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
