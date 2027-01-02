package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	"github.com/DUElost/stability-test-platform/agent-go/internal/outbox"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func waitResumeRecoveryCondition(t *testing.T, timeout time.Duration, desc string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", desc)
}

func sampleOutboxResumeReport(jobID int64, epoch uint64, leaseToken uint64, hostID string) *agentv2.JobCompletionReport {
	return &agentv2.JobCompletionReport{
		CompletionId:      fmt.Sprintf("comp-%d-e%d-l%d", jobID, epoch, leaseToken),
		PlanRunId:         71,
		RootPlanRunId:     71,
		JobId:             jobID,
		HostId:            hostID,
		DeviceSerial:      "SER-RESUME-1",
		ExecutionEpoch:    epoch,
		LeaseFencingToken: leaseToken,
		TerminalStatus:    agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED,
		TerminationReason: "completed",
		TeardownStatus:    "clean",
		DisarmResults: []*agentv2.FamilyDisarmResult{
			{ObligationFamily: "monkey", Result: agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED, ProbeEvidence: "pid_gone"},
		},
		LogStreamFinalSeq:  3,
		LogOccurrenceCount: 3,
		LogStreamComplete:  true,
	}
}

func TestOutboxResumeHandshakeGrantedPromotesEpochAndReplaysToAccepted(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "cp-outbox-resume"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cpClient.Close()
	if err := cpClient.EnsureTopology(cpCtx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	const (
		hostID     = "host-outbox-resume"
		jobID      = int64(7101)
		leaseToken = uint64(55)
	)
	stateDir := t.TempDir()
	obStore, err := outbox.Open(filepath.Join(stateDir, "outbox"))
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	saved, err := obStore.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID))
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	oldDigest := saved.GetTerminalPayloadDigest()

	evStream, err := cpClient.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	resumeCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_outbox_resume_req_7101",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(jobID, "resume_request"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer(resume_request): %v", err)
	}
	completeCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_outbox_resume_complete_7101",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(jobID, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer(complete): %v", err)
	}

	runCtx, cancelRun := context.WithCancel(context.Background())
	defer cancelRun()
	agentNC, err := natsclient.Connect(runCtx, natsclient.Config{URL: natsURL, HostID: hostID})
	if err != nil {
		t.Fatalf("agent Connect: %v", err)
	}
	defer agentNC.Close()

	var wg sync.WaitGroup
	obDisp, err := outbox.NewDispatcher(obStore, agentNC, outbox.DispatcherConfig{
		InitialRetry: 50 * time.Millisecond,
		MaxRetry:     100 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	engMgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, daemonTestExecutor{}, agentNC, obDisp, nil, obStore)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	resumeCoord := newOutboxResumeCoordinator(runCtx, agentNC, obStore, obDisp, hostID, &wg, t.Logf)
	resumeCoord.maxAttempts = 3
	resumeCoord.attemptTimeout = 2 * time.Second
	resumeCoord.initialBackoff = 10 * time.Millisecond
	handler := buildCommandHandler(engMgr, obStore, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(resumeCoord))

	wg.Add(1)
	go func() {
		defer wg.Done()
		_ = obDisp.Run(runCtx)
	}()

	// 1. Outbox initially replays e1 completion report.
	msg, err := completeCons.Next(jetstream.FetchMaxWait(3 * time.Second))
	if err != nil {
		t.Fatalf("initial e1 completion not published: %v", err)
	}
	_ = msg.Ack()
	var env agentv2.Envelope
	if err := proto.Unmarshal(msg.Data(), &env); err != nil {
		t.Fatalf("unmarshal e1 completion: %v", err)
	}
	if rep := env.GetJobCompletionReport(); rep == nil || rep.GetCompletionId() != oldID || rep.GetExecutionEpoch() != 1 {
		t.Fatalf("unexpected initial completion report: %+v", rep)
	}

	// 2. Control plane rejects with STALE_EPOCH_OR_LEASE + resume handshake detail.
	out := handler(runCtx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      oldID,
				JobId:             jobID,
				ExecutionEpoch:    1,
				LeaseFencingToken: leaseToken,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:            outbox.AckDetailUnknownJobRequiresResumeHandshake,
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("resume-required ack disposition = %v, want CommandAck", out.Disposition)
	}
	// The durable completion report must be retained (never deleted by ApplyAck).
	if cur, ok := obStore.Get(oldID); !ok || cur.GetCompletionId() != oldID || cur.GetExecutionEpoch() != 1 {
		t.Fatalf("outbox report deleted/mutated on resume-required ACK: ok=%v rep=%+v", ok, cur)
	}

	// 3. Coordinator publishes a bounded JobResumeRequest.
	resumeMsg, err := resumeCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("JobResumeRequest not published on resume_request subject: %v", err)
	}
	_ = resumeMsg.Ack()
	var resumeEnv agentv2.Envelope
	if err := proto.Unmarshal(resumeMsg.Data(), &resumeEnv); err != nil {
		t.Fatalf("unmarshal JobResumeRequest: %v", err)
	}
	req := resumeEnv.GetJobResumeRequest()
	if req == nil ||
		req.GetJobId() != jobID ||
		req.GetHostId() != hostID ||
		req.GetDeviceSerial() != "SER-RESUME-1" ||
		req.GetCurrentExecutionEpoch() != 1 ||
		req.GetLeaseFencingToken() != leaseToken ||
		strings.TrimSpace(req.GetRequestId()) == "" ||
		req.GetResumeAttempt() != 1 {
		t.Fatalf("unexpected JobResumeRequest: %+v", req)
	}

	// 4. Control plane grants epoch 2 via handler (engine job not active -> outbox coordinator).
	out = handler(runCtx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobResumeResponse{
			JobResumeResponse: &agentv2.JobResumeResponse{
				RequestId:             req.GetRequestId(),
				JobId:                 jobID,
				Granted:               true,
				GrantedExecutionEpoch: 2,
				LeaseFencingToken:     leaseToken,
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("resume response disposition = %v, want CommandAck", out.Disposition)
	}

	newID := fmt.Sprintf("comp-%d-e2-l%d", jobID, leaseToken)
	waitResumeRecoveryCondition(t, 4*time.Second, "outbox promoted to epoch 2", func() bool {
		_, oldOK := obStore.Get(oldID)
		promoted, newOK := obStore.Get(newID)
		return !oldOK && newOK && promoted.GetExecutionEpoch() == 2
	})
	promoted, _ := obStore.Get(newID)
	wantDigest, err := outbox.ComputeTerminalPayloadDigest(promoted)
	if err != nil {
		t.Fatalf("ComputeTerminalPayloadDigest: %v", err)
	}
	if promoted.GetTerminalPayloadDigest() != wantDigest || promoted.GetTerminalPayloadDigest() == oldDigest {
		t.Fatalf("promoted digest mismatch: got=%q want=%q old=%q",
			promoted.GetTerminalPayloadDigest(), wantDigest, oldDigest)
	}
	oldPath := filepath.Join(stateDir, "outbox", oldID+".pb")
	if _, err := os.Stat(oldPath); !os.IsNotExist(err) {
		t.Fatalf("old outbox .pb still present after promotion: stat err=%v", err)
	}
	newPath := filepath.Join(stateDir, "outbox", newID+".pb")
	if _, err := os.Stat(newPath); err != nil {
		t.Fatalf("promoted outbox .pb missing: %v", err)
	}

	// 5. Outbox dispatcher replays the promoted e2 report.
	var replayed *agentv2.JobCompletionReport
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) && replayed == nil {
		m, nextErr := completeCons.Next(jetstream.FetchMaxWait(500 * time.Millisecond))
		if nextErr != nil {
			continue
		}
		_ = m.Ack()
		var e agentv2.Envelope
		if proto.Unmarshal(m.Data(), &e) == nil {
			if r := e.GetJobCompletionReport(); r != nil && r.GetCompletionId() == newID {
				replayed = r
			}
		}
	}
	if replayed == nil {
		t.Fatalf("promoted e2 completion report was not replayed")
	}
	if replayed.GetExecutionEpoch() != 2 ||
		replayed.GetLeaseFencingToken() != leaseToken ||
		replayed.GetTerminalPayloadDigest() != wantDigest {
		t.Fatalf("replayed e2 report mismatch: %+v", replayed)
	}

	// 6. TERMINAL_ACK_ACCEPTED(e2) clears the outbox completely.
	out = handler(runCtx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      newID,
				JobId:             jobID,
				ExecutionEpoch:    2,
				LeaseFencingToken: leaseToken,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("accepted ack disposition = %v, want CommandAck", out.Disposition)
	}
	if got := obStore.Len(); got != 0 {
		t.Fatalf("outbox.Len = %d, want 0 after ACCEPTED(e2)", got)
	}
	entries, err := os.ReadDir(filepath.Join(stateDir, "outbox"))
	if err != nil {
		t.Fatalf("ReadDir(outbox): %v", err)
	}
	for _, de := range entries {
		if strings.HasSuffix(de.Name(), ".pb") {
			t.Fatalf("leftover outbox .pb file after ACCEPTED: %s", de.Name())
		}
	}

	cancelRun()
	waitGroupWait(t, &wg, 5*time.Second, "outbox resume granted test cleanup")
}

func TestOutboxResumeHandshakeRejectedCleansDeadEntry(t *testing.T) {
	natsURL := startEmbeddedNATSForDaemon(t)
	cpCtx, cancelCP := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancelCP()
	cpClient, err := natsclient.Connect(cpCtx, natsclient.Config{URL: natsURL, HostID: "cp-outbox-reject"})
	if err != nil {
		t.Fatalf("cp Connect: %v", err)
	}
	defer cpClient.Close()
	if err := cpClient.EnsureTopology(cpCtx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	const (
		hostID     = "host-outbox-reject"
		jobID      = int64(7102)
		leaseToken = uint64(56)
	)
	dir := t.TempDir()
	obStore, err := outbox.Open(dir)
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	if _, err := obStore.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID)); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}

	evStream, err := cpClient.JetStream().Stream(cpCtx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream(STP_EVENTS): %v", err)
	}
	resumeCons, err := evStream.CreateOrUpdateConsumer(cpCtx, jetstream.ConsumerConfig{
		Durable:       "cp_outbox_resume_req_7102",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(jobID, "resume_request"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}

	runCtx, cancelRun := context.WithCancel(context.Background())
	defer cancelRun()
	agentNC, err := natsclient.Connect(runCtx, natsclient.Config{URL: natsURL, HostID: hostID})
	if err != nil {
		t.Fatalf("agent Connect: %v", err)
	}
	defer agentNC.Close()

	var wg sync.WaitGroup
	obDisp, err := outbox.NewDispatcher(obStore, agentNC, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	engMgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, daemonTestExecutor{}, agentNC, obDisp, nil, obStore)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	resumeCoord := newOutboxResumeCoordinator(runCtx, agentNC, obStore, obDisp, hostID, &wg, t.Logf)
	resumeCoord.maxAttempts = 3
	resumeCoord.attemptTimeout = 2 * time.Second
	resumeCoord.initialBackoff = 10 * time.Millisecond
	handler := buildCommandHandler(engMgr, obStore, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(resumeCoord))

	// Trigger via lease_expired detail variant.
	out := handler(runCtx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      oldID,
				JobId:             jobID,
				ExecutionEpoch:    1,
				LeaseFencingToken: leaseToken,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:            outbox.AckDetailLeaseExpired,
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("ack disposition = %v, want CommandAck", out.Disposition)
	}
	if obStore.Len() != 1 {
		t.Fatalf("outbox entry deleted on lease_expired ACK")
	}

	resumeMsg, err := resumeCons.Next(jetstream.FetchMaxWait(4 * time.Second))
	if err != nil {
		t.Fatalf("JobResumeRequest not published: %v", err)
	}
	_ = resumeMsg.Ack()
	var resumeEnv agentv2.Envelope
	if err := proto.Unmarshal(resumeMsg.Data(), &resumeEnv); err != nil {
		t.Fatalf("unmarshal JobResumeRequest: %v", err)
	}
	req := resumeEnv.GetJobResumeRequest()
	if req == nil || strings.TrimSpace(req.GetRequestId()) == "" {
		t.Fatalf("unexpected JobResumeRequest: %+v", req)
	}

	out = handler(runCtx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobResumeResponse{
			JobResumeResponse: &agentv2.JobResumeResponse{
				RequestId:         req.GetRequestId(),
				JobId:             jobID,
				Granted:           false,
				RejectReason:      "lease_missing",
				LeaseFencingToken: leaseToken,
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("resume response disposition = %v, want CommandAck", out.Disposition)
	}

	waitResumeRecoveryCondition(t, 3*time.Second, "dead outbox entry cleaned", func() bool {
		return obStore.Len() == 0
	})
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("ReadDir: %v", err)
	}
	for _, de := range entries {
		if strings.HasSuffix(de.Name(), ".pb") {
			t.Fatalf("dead outbox .pb not removed: %s", de.Name())
		}
	}
	// No endless loop: coordinator sends exactly one request and stops.
	if extra, err := resumeCons.Next(jetstream.FetchMaxWait(250 * time.Millisecond)); err == nil {
		_ = extra.Ack()
		t.Fatalf("coordinator kept looping after granted=false rejection")
	}

	cancelRun()
	waitGroupWait(t, &wg, 5*time.Second, "outbox resume rejected test cleanup")
}

type failingResumePublisher struct {
	mu       sync.Mutex
	attempts int
	subjects []string
}

func (p *failingResumePublisher) PublishEventEnvelope(_ context.Context, subject, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if _, ok := env.Payload.(*agentv2.Envelope_JobResumeRequest); ok {
		p.mu.Lock()
		p.attempts++
		p.subjects = append(p.subjects, subject)
		p.mu.Unlock()
	}
	return nil, errors.New("simulated transient publish failure")
}

func (p *failingResumePublisher) attemptSnapshot() (int, []string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.attempts, append([]string(nil), p.subjects...)
}

func TestOutboxResumeCoordinatorTransientFailureRetainsEntryAndSingleFlights(t *testing.T) {
	const (
		hostID     = "host-outbox-transient"
		jobID      = int64(7103)
		leaseToken = uint64(57)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	if _, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID)); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	rep, ok := store.Get(oldID)
	if !ok {
		t.Fatalf("Get(%s) failed", oldID)
	}
	pub := &failingResumePublisher{}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, pub, store, nil, hostID, &wg, t.Logf)
	coord.maxAttempts = 3
	coord.attemptTimeout = 30 * time.Millisecond
	coord.initialBackoff = 5 * time.Millisecond

	coord.Trigger(rep)
	// A duplicate trigger while the first handshake is in flight is deduped.
	coord.Trigger(rep)
	waitGroupWait(t, &wg, 3*time.Second, "transient coordinator attempts")

	if store.Len() != 1 {
		t.Fatalf("store.Len = %d, want 1 (transient failure must retain durable entry)", store.Len())
	}
	attempts, subjects := pub.attemptSnapshot()
	if attempts != 3 {
		t.Fatalf("publish attempts = %d, want bounded maxAttempts=3 (single-flight)", attempts)
	}
	wantSubject := natsclient.JobEventSubject(jobID, "resume_request")
	for _, subject := range subjects {
		if subject != wantSubject {
			t.Fatalf("resume request subject = %q, want %q", subject, wantSubject)
		}
	}
	coord.mu.Lock()
	activeLen := len(coord.active)
	pendingLen := len(coord.pending)
	coord.mu.Unlock()
	if activeLen != 0 || pendingLen != 0 {
		t.Fatalf("coordinator leaked state after attempts: active=%d pending=%d", activeLen, pendingLen)
	}
}

func TestReconnectRecoveryLoopCoalescesAndCancelsCleanly(t *testing.T) {
	t.Run("signal_reconnect_never_blocks", func(t *testing.T) {
		ch := make(chan struct{}, 1)
		done := make(chan struct{})
		go func() {
			for i := 0; i < 100; i++ {
				signalReconnect(ch)
			}
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(time.Second):
			t.Fatalf("signalReconnect blocked on a full buffer")
		}
		if len(ch) != 1 {
			t.Fatalf("buffered reconnect signals = %d, want 1", len(ch))
		}
	})

	t.Run("on_reconnect_callback_nonblocking_and_coalesces", func(t *testing.T) {
		ch := make(chan struct{}, 1)
		var (
			mu       sync.Mutex
			logCount int
		)
		cb := makeReconnectCallback(func(string, ...any) {
			mu.Lock()
			logCount++
			mu.Unlock()
		}, ch)
		done := make(chan struct{})
		go func() {
			for i := 0; i < 5; i++ {
				cb("nats://redacted")
			}
			close(done)
		}()
		select {
		case <-done:
		case <-time.After(time.Second):
			t.Fatalf("OnReconnect callback blocked on reconnect channel")
		}
		mu.Lock()
		gotLogs := logCount
		mu.Unlock()
		if gotLogs != 5 {
			t.Fatalf("OnReconnect log count = %d, want 5", gotLogs)
		}
		if len(ch) != 1 {
			t.Fatalf("coalesced reconnect buffer len = %d, want 1", len(ch))
		}
	})

	t.Run("burst_coalesces_and_cancel_stops_loop", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		ch := make(chan struct{}, 1)
		resumeEntered := make(chan struct{})
		resumeRelease := make(chan struct{})
		var firstResumeOnce sync.Once

		var (
			mu      sync.Mutex
			events  []string
			counts  = map[string]int{}
			counter = func(name string) int {
				mu.Lock()
				defer mu.Unlock()
				counts[name]++
				return counts[name]
			}
		)
		record := func(name string) {
			mu.Lock()
			events = append(events, name)
			mu.Unlock()
		}
		_get := func(name string) int {
			mu.Lock()
			defer mu.Unlock()
			return counts[name]
		}

		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			runReconnectRecoveryLoop(
				ctx,
				ch,
				func(context.Context) {
					record("refresh")
					counter("refresh")
				},
				func() {
					record("notify")
					counter("notify")
				},
				func(c context.Context) {
					record("resume")
					counter("resume")
					firstResumeOnce.Do(func() {
						close(resumeEntered)
						select {
						case <-resumeRelease:
						case <-c.Done():
						}
					})
				},
				nil,
			)
		}()

		// Burst of reconnect callbacks before the loop consumes any signal
		// coalesces into a single recovery cycle.
		for i := 0; i < 5; i++ {
			signalReconnect(ch)
		}
		select {
		case <-resumeEntered:
		case <-time.After(time.Second):
			t.Fatalf("reconnect recovery cycle never ran")
		}
		if _get("refresh") != 1 || _get("notify") != 1 || _get("resume") != 1 {
			t.Fatalf("expected exactly one recovery cycle, got counts=%v", counts)
		}
		mu.Lock()
		order := append([]string(nil), events...)
		mu.Unlock()
		if len(order) != 3 || order[0] != "refresh" || order[1] != "notify" || order[2] != "resume" {
			t.Fatalf("recovery cycle order = %v, want [refresh notify resume]", order)
		}

		// Additional bursts while the cycle is busy coalesce to one queued signal.
		for i := 0; i < 5; i++ {
			signalReconnect(ch)
		}
		close(resumeRelease)
		waitResumeRecoveryCondition(t, 2*time.Second, "coalesced second recovery cycle", func() bool {
			return _get("resume") == 2
		})
		time.Sleep(80 * time.Millisecond)
		if _get("refresh") != 2 || _get("notify") != 2 || _get("resume") != 2 {
			t.Fatalf("burst did not coalesce to 2 cycles: counts=%v", counts)
		}

		cancel()
		waitGroupWait(t, &wg, 2*time.Second, "reconnect loop cancellation")
	})

	t.Run("cancel_during_blocked_resume_exits_cleanly", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		ch := make(chan struct{}, 1)
		entered := make(chan struct{})
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			runReconnectRecoveryLoop(
				ctx,
				ch,
				nil,
				nil,
				func(c context.Context) {
					close(entered)
					<-c.Done()
				},
				func(string, ...any) {},
			)
		}()
		signalReconnect(ch)
		select {
		case <-entered:
		case <-time.After(time.Second):
			t.Fatalf("resume callback never entered")
		}
		cancel()
		waitGroupWait(t, &wg, 2*time.Second, "cancel during blocked resume")
	})
}

func waitGroupWait(t *testing.T, wg *sync.WaitGroup, timeout time.Duration, desc string) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(timeout):
		t.Fatalf("timed out waiting for %s (possible goroutine leak)", desc)
	}
}

type resumeTestEventSink struct{}

func (resumeTestEventSink) PutJobProgress(context.Context, *agentv2.StageProgressEvent) (uint64, error) {
	return 0, nil
}

func (resumeTestEventSink) PublishEventEnvelope(context.Context, string, string, *agentv2.Envelope) (*jetstream.PubAck, error) {
	return &jetstream.PubAck{}, nil
}

// outboxIdempotentPeerPublisher models Unit 2 ingest_job_resume_request branch
// A/B: the first request commits UNKNOWN(e1)->RUNNING(e2) but its grant
// response is lost; only a retry with the SAME request_id replays granted e2,
// while a different request_id is rejected as stale_execution_epoch.
type outboxIdempotentPeerPublisher struct {
	mu       sync.Mutex
	coord    *outboxResumeCoordinator
	requests []*agentv2.JobResumeRequest
	msgIDs   []string
}

func (p *outboxIdempotentPeerPublisher) PublishEventEnvelope(_ context.Context, _ string, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	req := env.GetJobResumeRequest()
	if req == nil {
		return &jetstream.PubAck{}, nil
	}
	p.mu.Lock()
	p.msgIDs = append(p.msgIDs, msgID)
	p.requests = append(p.requests, proto.Clone(req).(*agentv2.JobResumeRequest))
	n := len(p.requests)
	firstID := p.requests[0].GetRequestId()
	coord := p.coord
	p.mu.Unlock()
	if n == 1 || coord == nil {
		return &jetstream.PubAck{}, nil
	}
	if req.GetRequestId() == firstID {
		coord.HandleResponse(&agentv2.JobResumeResponse{
			RequestId:             req.GetRequestId(),
			JobId:                 req.GetJobId(),
			Granted:               true,
			GrantedExecutionEpoch: 2,
			LeaseFencingToken:     req.GetLeaseFencingToken(),
		})
	} else {
		coord.HandleResponse(&agentv2.JobResumeResponse{
			RequestId:         req.GetRequestId(),
			JobId:             req.GetJobId(),
			Granted:           false,
			RejectReason:      "stale_execution_epoch",
			LeaseFencingToken: req.GetLeaseFencingToken(),
		})
	}
	return &jetstream.PubAck{}, nil
}

func (p *outboxIdempotentPeerPublisher) snapshot() ([]*agentv2.JobResumeRequest, []string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	reqs := make([]*agentv2.JobResumeRequest, len(p.requests))
	for i, r := range p.requests {
		reqs[i] = proto.Clone(r).(*agentv2.JobResumeRequest)
	}
	ids := append([]string(nil), p.msgIDs...)
	return reqs, ids
}

type outboxRejectingPeerPublisher struct {
	mu           sync.Mutex
	coord        *outboxResumeCoordinator
	rejectReason string
	requests     []*agentv2.JobResumeRequest
	msgIDs       []string
}

func (p *outboxRejectingPeerPublisher) PublishEventEnvelope(_ context.Context, _ string, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	req := env.GetJobResumeRequest()
	if req == nil {
		return &jetstream.PubAck{}, nil
	}
	p.mu.Lock()
	p.msgIDs = append(p.msgIDs, msgID)
	p.requests = append(p.requests, proto.Clone(req).(*agentv2.JobResumeRequest))
	coord := p.coord
	reason := p.rejectReason
	p.mu.Unlock()
	if coord != nil {
		coord.HandleResponse(&agentv2.JobResumeResponse{
			RequestId:         req.GetRequestId(),
			JobId:             req.GetJobId(),
			Granted:           false,
			RejectReason:      reason,
			LeaseFencingToken: req.GetLeaseFencingToken(),
		})
	}
	return &jetstream.PubAck{}, nil
}

func (p *outboxRejectingPeerPublisher) requestCount() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.requests)
}

func TestOutboxResumeLostGrantResponsePromotesEpochAndAcceptedClears(t *testing.T) {
	const (
		hostID     = "host-outbox-lost"
		jobID      = int64(94778)
		leaseToken = uint64(77)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	saved, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID))
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	oldDigest := saved.GetTerminalPayloadDigest()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	peer := &outboxIdempotentPeerPublisher{}
	obDisp, err := outbox.NewDispatcher(store, peer, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	engMgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, daemonTestExecutor{}, resumeTestEventSink{}, obDisp, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, peer, store, obDisp, hostID, &wg, t.Logf)
	peer.coord = coord
	coord.maxAttempts = 2
	coord.attemptTimeout = 30 * time.Millisecond
	coord.initialBackoff = 1 * time.Millisecond
	handler := buildCommandHandler(engMgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))

	rep, ok := store.Get(oldID)
	if !ok {
		t.Fatalf("Get(%s) failed", oldID)
	}
	coord.Trigger(rep)
	waitGroupWait(t, &wg, 2*time.Second, "lost-grant resume attempts")

	reqs, msgIDs := peer.snapshot()
	if len(reqs) != 2 {
		t.Fatalf("published resume requests = %d, want 2", len(reqs))
	}
	wantRequestID := fmt.Sprintf("outbox-resume-%s-e1-l%d", oldID, leaseToken)
	for i, req := range reqs {
		if req.GetRequestId() != wantRequestID {
			t.Fatalf("request[%d] request_id = %q, want stable deterministic %q", i, req.GetRequestId(), wantRequestID)
		}
		if req.GetCurrentExecutionEpoch() != 1 || req.GetLeaseFencingToken() != leaseToken {
			t.Fatalf("request[%d] epoch/token mismatch: %+v", i, req)
		}
	}
	if reqs[0].GetResumeAttempt() != 1 || reqs[1].GetResumeAttempt() != 2 {
		t.Fatalf("attempts = %d/%d, want 1/2", reqs[0].GetResumeAttempt(), reqs[1].GetResumeAttempt())
	}
	if len(msgIDs) != 2 || msgIDs[0] == "" || msgIDs[1] == "" || msgIDs[0] == msgIDs[1] {
		t.Fatalf("Nats-Msg-Id must be unique per publish: %v", msgIDs)
	}

	newID := fmt.Sprintf("comp-%d-e2-l%d", jobID, leaseToken)
	if store.Len() != 1 {
		t.Fatalf("store.Len = %d, want 1 after promote", store.Len())
	}
	if _, ok := store.Get(oldID); ok {
		t.Fatalf("old completion_id still present after promote")
	}
	promoted, ok := store.Get(newID)
	if !ok || promoted.GetExecutionEpoch() != 2 {
		t.Fatalf("promoted entry missing/wrong: ok=%v rep=%+v", ok, promoted)
	}
	wantDigest, err := outbox.ComputeTerminalPayloadDigest(promoted)
	if err != nil {
		t.Fatalf("ComputeTerminalPayloadDigest: %v", err)
	}
	if promoted.GetTerminalPayloadDigest() != wantDigest || promoted.GetTerminalPayloadDigest() == oldDigest {
		t.Fatalf("promoted digest not recomputed: got=%q want=%q old=%q",
			promoted.GetTerminalPayloadDigest(), wantDigest, oldDigest)
	}

	// TERMINAL_ACK_ACCEPTED(e2) through the real command handler clears the outbox.
	out := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{
			JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      newID,
				JobId:             jobID,
				ExecutionEpoch:    2,
				LeaseFencingToken: leaseToken,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			},
		}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("accepted ack disposition = %v, want CommandAck", out.Disposition)
	}
	if got := store.Len(); got != 0 {
		t.Fatalf("outbox.Len = %d, want 0 after TERMINAL_ACK_ACCEPTED(e2)", got)
	}
}

func TestIsDefinitiveOutboxRejectReason(t *testing.T) {
	cases := []struct {
		reason string
		want   bool
	}{
		{"", false},
		{"stale_execution_epoch", false},
		{"unknown_new_reason", false},
		{"job_already_terminal", false},
		{"job_already_terminal:FAILED", true},
		{"job_already_terminal:COMPLETED", true},
		{"job_already_terminal:ABORTED", true},
		{" job_already_terminal:FAILED ", true},
		{"job_not_found", true},
		{"stream_state_missing", true},
		{"lease_missing", true},
		{"lease_owned_by_other", true},
		{"lease_fencing_token_mismatch", true},
		{"stream_lease_token_mismatch", true},
		{"host_mismatch", true},
		{"device_serial_mismatch", true},
		{" lease_missing ", true},
	}
	for _, tc := range cases {
		if got := isDefinitiveOutboxRejectReason(tc.reason); got != tc.want {
			t.Fatalf("isDefinitiveOutboxRejectReason(%q) = %v, want %v", tc.reason, got, tc.want)
		}
	}
}

func TestOutboxResumeNonDefinitiveRejectionRetainsEntry(t *testing.T) {
	for _, reason := range []string{"stale_execution_epoch", "some_unknown_reason"} {
		t.Run(reason, func(t *testing.T) {
			const (
				hostID     = "host-outbox-nodelete"
				jobID      = int64(94779)
				leaseToken = uint64(78)
			)
			store, err := outbox.Open(t.TempDir())
			if err != nil {
				t.Fatalf("outbox.Open: %v", err)
			}
			oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
			if _, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID)); err != nil {
				t.Fatalf("Enqueue: %v", err)
			}
			rep, _ := store.Get(oldID)
			var wg sync.WaitGroup
			peer := &outboxRejectingPeerPublisher{rejectReason: reason}
			coord := newOutboxResumeCoordinator(context.Background(), peer, store, nil, hostID, &wg, t.Logf)
			peer.coord = coord
			coord.maxAttempts = 3
			coord.attemptTimeout = 30 * time.Millisecond
			coord.initialBackoff = 1 * time.Millisecond

			coord.Trigger(rep)
			waitGroupWait(t, &wg, 2*time.Second, "non-definitive rejection")

			if got := store.Len(); got != 1 {
				t.Fatalf("outbox.Len = %d, want 1 (non-definitive rejection must not delete disk report)", got)
			}
			kept, ok := store.Get(oldID)
			if !ok || kept.GetExecutionEpoch() != 1 {
				t.Fatalf("original outbox report missing/mutated after %q: ok=%v rep=%+v", reason, ok, kept)
			}
			if n := peer.requestCount(); n < 1 || n > 3 {
				t.Fatalf("resume requests = %d, want bounded 1..3", n)
			}
			coord.mu.Lock()
			activeLen := len(coord.active)
			pendingLen := len(coord.pending)
			coord.mu.Unlock()
			if activeLen != 0 || pendingLen != 0 {
				t.Fatalf("coordinator leaked state: active=%d pending=%d", activeLen, pendingLen)
			}
		})
	}
}

func TestOutboxResumeDefinitiveRejectionCleansDeadEntry(t *testing.T) {
	reasons := []string{
		"job_already_terminal:FAILED",
		"job_not_found",
		"stream_state_missing",
		"lease_missing",
		"lease_owned_by_other",
		"lease_fencing_token_mismatch",
		"stream_lease_token_mismatch",
		"host_mismatch",
		"device_serial_mismatch",
	}
	for _, reason := range reasons {
		t.Run(reason, func(t *testing.T) {
			const (
				hostID     = "host-outbox-definitive"
				jobID      = int64(94780)
				leaseToken = uint64(79)
			)
			store, err := outbox.Open(t.TempDir())
			if err != nil {
				t.Fatalf("outbox.Open: %v", err)
			}
			oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
			if _, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID)); err != nil {
				t.Fatalf("Enqueue: %v", err)
			}
			rep, _ := store.Get(oldID)
			var wg sync.WaitGroup
			peer := &outboxRejectingPeerPublisher{rejectReason: reason}
			coord := newOutboxResumeCoordinator(context.Background(), peer, store, nil, hostID, &wg, t.Logf)
			peer.coord = coord
			coord.maxAttempts = 2
			coord.attemptTimeout = 30 * time.Millisecond
			coord.initialBackoff = 1 * time.Millisecond

			coord.Trigger(rep)
			waitGroupWait(t, &wg, 2*time.Second, "definitive rejection cleanup")

			if got := store.Len(); got != 0 {
				t.Fatalf("outbox.Len = %d, want 0 after definitive rejection %q", got, reason)
			}
			if n := peer.requestCount(); n != 1 {
				t.Fatalf("resume requests = %d, want 1 (cleanup terminates coordinator)", n)
			}
		})
	}
}

type resumeBlockingExecutor struct {
	entered chan struct{}
	release chan struct{}
	once    sync.Once
}

func (e *resumeBlockingExecutor) Execute(ctx context.Context, sctx engine.StepContext) (engine.StepResult, error) {
	if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH {
		e.once.Do(func() { close(e.entered) })
		select {
		case <-e.release:
			return engine.StepResult{ExitCode: 0, ActivePID: 42, LaunchVerified: true}, nil
		case <-ctx.Done():
			return engine.StepResult{}, ctx.Err()
		}
	}
	return engine.StepResult{ExitCode: 0, ReadbackConfirmed: true, ProbeEvidence: "pid_gone"}, nil
}

type unit2HandoffSnapshot struct {
	requests          []*agentv2.JobResumeRequest
	msgIDs            []string
	completionReports []*agentv2.JobCompletionReport
	staleAcks         int
	acceptedAcks      int
	committedEpoch    uint64
	completedEpoch    uint64
	firstRequestID    string
}

// unit2HandoffPeer strictly models Unit 2 ingest_job_resume_request Branch A/B
// and ingest_job_completion semantics:
//   - the first resume request commits UNKNOWN(e1)->RUNNING(e2) but its grant
//     response is dropped (dropFirstGrant);
//   - a retry with the same request_id returns granted=true(e2) (Branch A);
//   - a different request_id is rejected as stale_execution_epoch (Branch B);
//   - an e1 completion report gets STALE_EPOCH_OR_LEASE/detail=stale_epoch;
//   - an e2 completion report gets TERMINAL_ACK_ACCEPTED.
type unit2HandoffPeer struct {
	mu             sync.Mutex
	handler        natsclient.CommandHandler
	dropFirstGrant bool

	requests          []*agentv2.JobResumeRequest
	msgIDs            []string
	completionReports []*agentv2.JobCompletionReport
	staleAcks         int
	acceptedAcks      int
	committedEpoch    uint64
	completedEpoch    uint64
	firstRequestID    string
	firstRequestCh    chan struct{}
	firstOnce         sync.Once
}

func newUnit2HandoffPeer(dropFirstGrant bool) *unit2HandoffPeer {
	return &unit2HandoffPeer{
		dropFirstGrant: dropFirstGrant,
		firstRequestCh: make(chan struct{}),
	}
}

func (p *unit2HandoffPeer) setHandler(h natsclient.CommandHandler) {
	p.mu.Lock()
	p.handler = h
	p.mu.Unlock()
}

func (p *unit2HandoffPeer) PutJobProgress(context.Context, *agentv2.StageProgressEvent) (uint64, error) {
	return 1, nil
}

func (p *unit2HandoffPeer) PublishEventEnvelope(ctx context.Context, _ string, msgID string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env == nil {
		return &jetstream.PubAck{}, nil
	}
	if req := env.GetJobResumeRequest(); req != nil {
		p.mu.Lock()
		p.requests = append(p.requests, proto.Clone(req).(*agentv2.JobResumeRequest))
		p.msgIDs = append(p.msgIDs, msgID)
		n := len(p.requests)
		if n == 1 {
			p.firstRequestID = req.GetRequestId()
			if p.committedEpoch < 2 {
				p.committedEpoch = 2
			}
		}
		firstID := p.firstRequestID
		h := p.handler
		p.mu.Unlock()
		if n == 1 {
			p.firstOnce.Do(func() { close(p.firstRequestCh) })
			if p.dropFirstGrant {
				return &jetstream.PubAck{}, nil
			}
		}
		if h != nil {
			resp := &agentv2.JobResumeResponse{
				RequestId:         req.GetRequestId(),
				JobId:             req.GetJobId(),
				LeaseFencingToken: req.GetLeaseFencingToken(),
			}
			if req.GetRequestId() == firstID {
				resp.Granted = true
				resp.GrantedExecutionEpoch = 2
			} else {
				resp.Granted = false
				resp.RejectReason = "stale_execution_epoch"
			}
			h(ctx, natsclient.ReceivedCommand{
				Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobResumeResponse{JobResumeResponse: resp}},
			})
		}
		return &jetstream.PubAck{}, nil
	}
	if rep := env.GetJobCompletionReport(); rep != nil {
		p.mu.Lock()
		p.completionReports = append(p.completionReports, proto.Clone(rep).(*agentv2.JobCompletionReport))
		committed := p.committedEpoch
		h := p.handler
		var ack *agentv2.JobCompletionAck
		if rep.GetExecutionEpoch() < committed {
			p.staleAcks++
			ack = &agentv2.JobCompletionAck{
				CompletionId:      rep.GetCompletionId(),
				JobId:             rep.GetJobId(),
				ExecutionEpoch:    rep.GetExecutionEpoch(),
				LeaseFencingToken: rep.GetLeaseFencingToken(),
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:            "stale_epoch",
			}
		} else {
			p.completedEpoch = rep.GetExecutionEpoch()
			p.acceptedAcks++
			ack = &agentv2.JobCompletionAck{
				CompletionId:      rep.GetCompletionId(),
				JobId:             rep.GetJobId(),
				ExecutionEpoch:    rep.GetExecutionEpoch(),
				LeaseFencingToken: rep.GetLeaseFencingToken(),
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			}
		}
		p.mu.Unlock()
		if h != nil {
			h(ctx, natsclient.ReceivedCommand{
				Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{JobCompletionAck: ack}},
			})
		}
		return &jetstream.PubAck{}, nil
	}
	return &jetstream.PubAck{}, nil
}

func (p *unit2HandoffPeer) snapshot() unit2HandoffSnapshot {
	p.mu.Lock()
	defer p.mu.Unlock()
	snap := unit2HandoffSnapshot{
		msgIDs:         append([]string(nil), p.msgIDs...),
		staleAcks:      p.staleAcks,
		acceptedAcks:   p.acceptedAcks,
		committedEpoch: p.committedEpoch,
		completedEpoch: p.completedEpoch,
		firstRequestID: p.firstRequestID,
	}
	for _, r := range p.requests {
		snap.requests = append(snap.requests, proto.Clone(r).(*agentv2.JobResumeRequest))
	}
	for _, r := range p.completionReports {
		snap.completionReports = append(snap.completionReports, proto.Clone(r).(*agentv2.JobCompletionReport))
	}
	return snap
}

func TestR4ActiveToOutboxHandoffLostGrantStaleAckFullChain(t *testing.T) {
	const (
		hostID     = "host-r4-e2e"
		jobID      = int64(94790)
		leaseToken = uint64(96)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	peer := newUnit2HandoffPeer(true)
	disp, err := outbox.NewDispatcher(store, peer, outbox.DispatcherConfig{
		InitialRetry: 20 * time.Millisecond,
		MaxRetry:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, peer, store, disp, hostID, &wg, t.Logf)
	coord.maxAttempts = 3
	coord.attemptTimeout = 100 * time.Millisecond
	coord.initialBackoff = 5 * time.Millisecond

	exec := &resumeBlockingExecutor{entered: make(chan struct{}), release: make(chan struct{})}
	mgr, err := engine.NewManager(engine.ManagerConfig{
		HostID: hostID,
		OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
			coord.RegisterHandoff(rep, activeResumeRequestID)
		},
		OnCancelTerminalResumeHandoff: func(completionID string) {
			coord.ClearHandoff(completionID)
		},
		OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
			coord.FinalizeTerminalHandoff(rep, activeResumeRequestID, promotedEpoch)
		},
	}, exec, peer, disp, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	handler := buildCommandHandler(mgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))
	peer.setHandler(handler)

	wg.Add(1)
	go func() {
		defer wg.Done()
		_ = disp.Run(ctx)
	}()

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r4-e2e", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: hostID, DeviceSerial: "S-R4-E2E", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-exec.entered:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}

	resumeDone := make(chan error, 1)
	go func() {
		_, e := mgr.ResumeActiveJob(ctx, jobID, 1, 2*time.Second, time.Millisecond)
		resumeDone <- e
	}()
	select {
	case <-peer.firstRequestCh:
	case <-time.After(2 * time.Second):
		t.Fatalf("active JobResumeRequest was never published")
	}
	// Unit 2 committed UNKNOWN(e1)->RUNNING(e2) but dropped the grant response.
	// Let the job finish naturally while R_active stays unresolved.
	close(exec.release)
	mgr.Wait()
	select {
	case <-resumeDone:
	case <-time.After(2 * time.Second):
		t.Fatalf("active resume did not exit after natural completion")
	}

	// The chain must converge: stale_epoch ACK intercepted (no delete), handoff
	// inherits R_active, peer replays granted e2, PromoteEpoch(e1->e2), replay
	// e2 gets ACCEPTED, outbox empties.
	waitResumeRecoveryCondition(t, 6*time.Second, "R4 active->outbox handoff convergence", func() bool {
		snap := peer.snapshot()
		return store.Len() == 0 &&
			snap.staleAcks >= 1 &&
			snap.acceptedAcks >= 1 &&
			snap.completedEpoch == 2 &&
			len(snap.requests) >= 2
	})
	snap := peer.snapshot()
	if snap.committedEpoch != 2 || snap.completedEpoch != 2 {
		t.Fatalf("peer epochs committed=%d completed=%d, want 2/2", snap.committedEpoch, snap.completedEpoch)
	}
	if snap.firstRequestID == "" {
		t.Fatalf("missing first active request_id")
	}
	for i, req := range snap.requests {
		if req.GetRequestId() != snap.firstRequestID {
			t.Fatalf("resume request[%d] request_id=%q, want inherited R_active %q",
				i, req.GetRequestId(), snap.firstRequestID)
		}
		if req.GetCurrentExecutionEpoch() != 1 || req.GetLeaseFencingToken() != leaseToken {
			t.Fatalf("resume request[%d] epoch/token mismatch: %+v", i, req)
		}
	}
	seenMsgIDs := map[string]struct{}{}
	for i, msgID := range snap.msgIDs {
		if msgID == "" {
			t.Fatalf("resume msgID[%d] is empty", i)
		}
		if _, dup := seenMsgIDs[msgID]; dup {
			t.Fatalf("duplicate resume Nats-Msg-Id %q in %v", msgID, snap.msgIDs)
		}
		seenMsgIDs[msgID] = struct{}{}
	}
	sawE1Stale := false
	for _, rep := range snap.completionReports {
		if rep.GetExecutionEpoch() == 1 {
			sawE1Stale = true
		}
		if rep.GetExecutionEpoch() > 2 {
			t.Fatalf("unexpected completion epoch %d", rep.GetExecutionEpoch())
		}
	}
	if !sawE1Stale {
		t.Fatalf("expected an e1 completion report to be published before promotion")
	}

	cancel()
	waitGroupWait(t, &wg, 3*time.Second, "R4 full chain cleanup")
}

type lateGrantPeer struct {
	mu               sync.Mutex
	handler          natsclient.CommandHandler
	acceptEpoch      uint64
	publishedReports []*agentv2.JobCompletionReport
	acceptedReports  []*agentv2.JobCompletionReport
}

func (p *lateGrantPeer) PutJobProgress(context.Context, *agentv2.StageProgressEvent) (uint64, error) {
	return 1, nil
}

func (p *lateGrantPeer) PublishEventEnvelope(ctx context.Context, _ string, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env == nil {
		return &jetstream.PubAck{}, nil
	}
	rep := env.GetJobCompletionReport()
	if rep == nil {
		return &jetstream.PubAck{}, nil
	}
	p.mu.Lock()
	p.publishedReports = append(p.publishedReports, proto.Clone(rep).(*agentv2.JobCompletionReport))
	doAccept := p.acceptEpoch > 0 && rep.GetExecutionEpoch() == p.acceptEpoch
	if doAccept {
		p.acceptedReports = append(p.acceptedReports, proto.Clone(rep).(*agentv2.JobCompletionReport))
	}
	h := p.handler
	p.mu.Unlock()
	if doAccept && h != nil {
		h(ctx, natsclient.ReceivedCommand{
			Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{JobCompletionAck: &agentv2.JobCompletionAck{
				CompletionId:      rep.GetCompletionId(),
				JobId:             rep.GetJobId(),
				ExecutionEpoch:    rep.GetExecutionEpoch(),
				LeaseFencingToken: rep.GetLeaseFencingToken(),
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				LeaseDisposition:  "released",
			}}},
		})
	}
	return &jetstream.PubAck{}, nil
}

func (p *lateGrantPeer) setHandler(h natsclient.CommandHandler) {
	p.mu.Lock()
	p.handler = h
	p.mu.Unlock()
}

func (p *lateGrantPeer) setAcceptEpoch(epoch uint64) {
	p.mu.Lock()
	p.acceptEpoch = epoch
	p.mu.Unlock()
}

func (p *lateGrantPeer) acceptedSnapshot() []*agentv2.JobCompletionReport {
	p.mu.Lock()
	defer p.mu.Unlock()
	out := make([]*agentv2.JobCompletionReport, 0, len(p.acceptedReports))
	for _, r := range p.acceptedReports {
		out = append(out, proto.Clone(r).(*agentv2.JobCompletionReport))
	}
	return out
}

func TestR4LateGrantAfterActiveJobCompletedPromotesByJobFence(t *testing.T) {
	const (
		hostID     = "host-r4-late-grant"
		jobID      = int64(94791)
		leaseToken = uint64(97)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	peer := &lateGrantPeer{}
	disp, err := outbox.NewDispatcher(store, peer, outbox.DispatcherConfig{
		InitialRetry: 20 * time.Millisecond,
		MaxRetry:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, peer, store, disp, hostID, &wg, t.Logf)
	coord.maxAttempts = 2
	coord.attemptTimeout = 100 * time.Millisecond
	coord.initialBackoff = 5 * time.Millisecond

	exec := &resumeBlockingExecutor{entered: make(chan struct{}), release: make(chan struct{})}
	// Deliberately no handoff hooks: the active job completes and leaves e1 in
	// the outbox; the late granted=true must still be absorbed via R4-A.
	mgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, exec, peer, disp, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	handler := buildCommandHandler(mgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))
	peer.setHandler(handler)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_ = disp.Run(ctx)
	}()

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r4-late-grant", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: hostID, DeviceSerial: "S-R4-LATE", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-exec.entered:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}
	close(exec.release)
	mgr.Wait()
	waitResumeRecoveryCondition(t, 2*time.Second, "e1 report persisted in outbox", func() bool {
		return store.Len() == 1 && store.Pending()[0].GetExecutionEpoch() == 1
	})
	oldID := store.Pending()[0].GetCompletionId()
	newID := fmt.Sprintf("comp-%d-e2-l%d", jobID, leaseToken)

	// Late granted=true reaches the handler after activeJobs no longer contains
	// the job and no coordinator waiter is pending.
	out := handler(ctx, natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobResumeResponse{JobResumeResponse: &agentv2.JobResumeResponse{
			RequestId:             "r-active-late",
			JobId:                 jobID,
			Granted:               true,
			GrantedExecutionEpoch: 2,
			LeaseFencingToken:     leaseToken,
		}}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("late grant disposition = %v, want CommandAck", out.Disposition)
	}
	if _, ok := store.Get(oldID); ok {
		t.Fatalf("old e1 completion_id still present after late-grant PromoteByJobFence")
	}
	promoted, ok := store.Get(newID)
	if !ok || promoted.GetExecutionEpoch() != 2 {
		t.Fatalf("outbox not promoted to e2 by late grant: ok=%v rep=%+v", ok, promoted)
	}

	// Notify wakes the dispatcher to replay e2; the peer accepts and the handler
	// clears the outbox.
	peer.setAcceptEpoch(2)
	waitResumeRecoveryCondition(t, 4*time.Second, "promoted e2 replayed and accepted", func() bool {
		accepted := peer.acceptedSnapshot()
		if store.Len() != 0 || len(accepted) == 0 {
			return false
		}
		for _, rep := range accepted {
			if rep.GetCompletionId() == newID && rep.GetExecutionEpoch() == 2 {
				return true
			}
		}
		return false
	})

	cancel()
	waitGroupWait(t, &wg, 3*time.Second, "late-grant test cleanup")
}

type raceEnqueueOutbox struct {
	*outbox.Dispatcher
	mu        sync.Mutex
	onEnqueue func(rep *agentv2.JobCompletionReport)
}

func (o *raceEnqueueOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	saved, err := o.Dispatcher.EnqueueAndNotify(rep)
	if err != nil {
		return saved, err
	}
	o.mu.Lock()
	cb := o.onEnqueue
	o.mu.Unlock()
	if cb != nil {
		cb(rep)
	}
	return saved, err
}

type handoffRequestSink struct {
	requests chan *agentv2.JobResumeRequest
}

func (s *handoffRequestSink) PutJobProgress(context.Context, *agentv2.StageProgressEvent) (uint64, error) {
	return 1, nil
}

func (s *handoffRequestSink) PublishEventEnvelope(_ context.Context, _ string, _ string, env *agentv2.Envelope) (*jetstream.PubAck, error) {
	if env != nil {
		if req := env.GetJobResumeRequest(); req != nil {
			select {
			case s.requests <- proto.Clone(req).(*agentv2.JobResumeRequest):
			default:
			}
		}
	}
	return &jetstream.PubAck{}, nil
}

func TestR4EnqueueEpochRaceFinalizePromotesPersistedE1ToE2(t *testing.T) {
	const (
		hostID     = "host-r4-race"
		jobID      = int64(94792)
		leaseToken = uint64(98)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	sink := &handoffRequestSink{requests: make(chan *agentv2.JobResumeRequest, 8)}
	disp, err := outbox.NewDispatcher(store, sink, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, sink, store, disp, hostID, &wg, t.Logf)
	coord.maxAttempts = 2
	coord.attemptTimeout = 100 * time.Millisecond
	coord.initialBackoff = 5 * time.Millisecond

	var (
		mgrMu        sync.Mutex
		mgr          *engine.Manager
		activeReqID  string
		raceErr      error
		raceObserved = make(chan struct{}, 1)
	)
	raceOutbox := &raceEnqueueOutbox{Dispatcher: disp}
	raceOutbox.onEnqueue = func(rep *agentv2.JobCompletionReport) {
		mgrMu.Lock()
		reqID := activeReqID
		m := mgr
		mgrMu.Unlock()
		err := m.HandleResumeResponse(&agentv2.JobResumeResponse{
			RequestId:             reqID,
			JobId:                 rep.GetJobId(),
			Granted:               true,
			GrantedExecutionEpoch: 2,
			LeaseFencingToken:     rep.GetLeaseFencingToken(),
		})
		mgrMu.Lock()
		raceErr = err
		mgrMu.Unlock()
		select {
		case raceObserved <- struct{}{}:
		default:
		}
	}

	exec := &resumeBlockingExecutor{entered: make(chan struct{}), release: make(chan struct{})}
	m, err := engine.NewManager(engine.ManagerConfig{
		HostID: hostID,
		OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
			coord.RegisterHandoff(rep, activeResumeRequestID)
		},
		OnCancelTerminalResumeHandoff: func(completionID string) {
			coord.ClearHandoff(completionID)
		},
		OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
			coord.FinalizeTerminalHandoff(rep, activeResumeRequestID, promotedEpoch)
		},
	}, exec, sink, raceOutbox, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	mgrMu.Lock()
	mgr = m
	mgrMu.Unlock()

	if err := m.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r4-race", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: hostID, DeviceSerial: "S-R4-RACE", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-exec.entered:
	case <-time.After(2 * time.Second):
		t.Fatalf("launch never started")
	}
	resumeDone := make(chan error, 1)
	go func() {
		_, e := m.ResumeActiveJob(ctx, jobID, 1, 2*time.Second, time.Millisecond)
		resumeDone <- e
	}()
	var req *agentv2.JobResumeRequest
	select {
	case req = <-sink.requests:
	case <-time.After(2 * time.Second):
		t.Fatalf("active resume request was never published")
	}
	mgrMu.Lock()
	activeReqID = req.GetRequestId()
	mgrMu.Unlock()

	close(exec.release)
	select {
	case <-raceObserved:
	case <-time.After(3 * time.Second):
		t.Fatalf("enqueue epoch-race callback was never invoked")
	}
	m.Wait()
	select {
	case err := <-resumeDone:
		if err != nil {
			t.Fatalf("ResumeActiveJob err = %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatalf("ResumeActiveJob did not return after race grant")
	}

	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	newID := fmt.Sprintf("comp-%d-e2-l%d", jobID, leaseToken)
	waitResumeRecoveryCondition(t, 2*time.Second, "finalize handoff promotes persisted e1 to e2", func() bool {
		_, oldOK := store.Get(oldID)
		promoted, newOK := store.Get(newID)
		return !oldOK && newOK && promoted.GetExecutionEpoch() == 2
	})
	if got := store.Len(); got != 1 {
		t.Fatalf("store.Len = %d, want 1", got)
	}
	mgrMu.Lock()
	gotErr := raceErr
	mgrMu.Unlock()
	if gotErr != nil {
		t.Fatalf("enqueue race HandleResumeResponse err = %v", gotErr)
	}
	coord.mu.Lock()
	handoffs := len(coord.handoffs)
	coord.mu.Unlock()
	if handoffs != 0 {
		t.Fatalf("handoff not cleared after finalize promotion: %d", handoffs)
	}
	cancel()
	waitGroupWait(t, &wg, 2*time.Second, "race test cleanup")
}

func TestOutboxResumeHandoffStaleExecutionEpochClearsHandoffAndConverges(t *testing.T) {
	const (
		hostID     = "host-r4-stale"
		jobID      = int64(94793)
		leaseToken = uint64(99)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	oldID := fmt.Sprintf("comp-%d-e1-l%d", jobID, leaseToken)
	if _, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID)); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	rep, _ := store.Get(oldID)
	peer := &outboxRejectingPeerPublisher{rejectReason: "stale_execution_epoch"}
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(context.Background(), peer, store, nil, hostID, &wg, t.Logf)
	peer.coord = coord
	coord.maxAttempts = 2
	coord.attemptTimeout = 30 * time.Millisecond
	coord.initialBackoff = time.Millisecond
	coord.RegisterHandoff(rep, "R-active-inherited")
	coord.Trigger(rep)
	waitGroupWait(t, &wg, 2*time.Second, "stale_execution_epoch handoff run")

	if store.Len() != 1 {
		t.Fatalf("store.Len = %d, want 1 (stale_execution_epoch must not delete disk)", store.Len())
	}
	if _, ok := store.Get(oldID); !ok {
		t.Fatalf("original e1 entry removed on stale_execution_epoch")
	}
	peer.mu.Lock()
	requestID := ""
	if len(peer.requests) > 0 {
		requestID = peer.requests[0].GetRequestId()
	}
	requestCount := len(peer.requests)
	peer.mu.Unlock()
	if requestID != "R-active-inherited" {
		t.Fatalf("resume request_id = %q, want inherited R-active %q", requestID, "R-active-inherited")
	}
	if requestCount != 1 {
		t.Fatalf("resume requests = %d, want 1 (no endless loop)", requestCount)
	}
	staleAck := &agentv2.JobCompletionAck{
		CompletionId:      oldID,
		JobId:             jobID,
		ExecutionEpoch:    1,
		LeaseFencingToken: leaseToken,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
		Detail:            "stale_epoch",
	}
	if coord.InterceptStaleEpochAck(staleAck) {
		t.Fatalf("handoff marker was not cleared after stale_execution_epoch")
	}
	coord.mu.Lock()
	handoffLen := len(coord.handoffs)
	coord.mu.Unlock()
	if handoffLen != 0 {
		t.Fatalf("handoffs map not cleared: %d", handoffLen)
	}

	// With the handoff cleared, the next ordinary stale_epoch ACK converges via
	// the existing ApplyAck cleanup path (no infinite hanging).
	disp, err := outbox.NewDispatcher(store, peer, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	mgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, daemonTestExecutor{}, resumeTestEventSink{}, disp, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	handler := buildCommandHandler(mgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))
	out := handler(context.Background(), natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{JobCompletionAck: staleAck}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("stale_epoch ack disposition = %v, want CommandAck", out.Disposition)
	}
	if store.Len() != 0 {
		t.Fatalf("store.Len = %d, want 0 after ordinary stale_epoch ACK convergence", store.Len())
	}
	peer.mu.Lock()
	afterCount := len(peer.requests)
	peer.mu.Unlock()
	if afterCount != 1 {
		t.Fatalf("ordinary stale_epoch ACK re-triggered resume handshake: requests=%d", afterCount)
	}
}

func TestInterceptStaleEpochAckExactFence(t *testing.T) {
	const (
		jobID      = int64(94794)
		leaseToken = uint64(100)
	)
	coord := newOutboxResumeCoordinator(context.Background(), nil, nil, nil, "host-fence", nil, t.Logf)
	rep := sampleOutboxResumeReport(jobID, 1, leaseToken, "host-fence")
	coord.RegisterHandoff(rep, "R-fence")
	baseAck := func() *agentv2.JobCompletionAck {
		return &agentv2.JobCompletionAck{
			CompletionId:      rep.GetCompletionId(),
			JobId:             jobID,
			ExecutionEpoch:    1,
			LeaseFencingToken: leaseToken,
			AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
			Detail:            "stale_epoch",
		}
	}
	if !coord.InterceptStaleEpochAck(baseAck()) {
		t.Fatalf("exact fence-matching stale_epoch ack must be intercepted")
	}
	if coord.InterceptStaleEpochAck(nil) {
		t.Fatalf("nil ack must not be intercepted")
	}
	if (*outboxResumeCoordinator)(nil).InterceptStaleEpochAck(baseAck()) {
		t.Fatalf("nil coordinator must not intercept")
	}
	badStatus := baseAck()
	badStatus.AckStatus = agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED
	if coord.InterceptStaleEpochAck(badStatus) {
		t.Fatalf("non-stale ack status must not be intercepted")
	}
	for _, detail := range []string{"", "unknown_job_requires_resume_handshake", "lease_expired", "stale_epoch_extra"} {
		ack := baseAck()
		ack.Detail = detail
		if coord.InterceptStaleEpochAck(ack) {
			t.Fatalf("detail %q must not be intercepted", detail)
		}
	}
	badJob := baseAck()
	badJob.JobId = jobID + 1
	if coord.InterceptStaleEpochAck(badJob) {
		t.Fatalf("job mismatch must not be intercepted")
	}
	badEpoch := baseAck()
	badEpoch.ExecutionEpoch = 2
	if coord.InterceptStaleEpochAck(badEpoch) {
		t.Fatalf("epoch mismatch must not be intercepted")
	}
	badToken := baseAck()
	badToken.LeaseFencingToken = leaseToken + 1
	if coord.InterceptStaleEpochAck(badToken) {
		t.Fatalf("token mismatch must not be intercepted")
	}
	badCID := baseAck()
	badCID.CompletionId = "comp-other-e1-l100"
	if coord.InterceptStaleEpochAck(badCID) {
		t.Fatalf("completion_id without handoff must not be intercepted")
	}
	coord.ClearHandoff(rep.GetCompletionId())
	if coord.InterceptStaleEpochAck(baseAck()) {
		t.Fatalf("cleared handoff must not be intercepted")
	}
}

func TestOrdinaryStaleEpochAckWithoutHandoffStillCleans(t *testing.T) {
	const (
		hostID     = "host-r4-ordinary"
		jobID      = int64(94795)
		leaseToken = uint64(101)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	rep, err := store.Enqueue(sampleOutboxResumeReport(jobID, 1, leaseToken, hostID))
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	disp, err := outbox.NewDispatcher(store, resumeTestEventSink{}, outbox.DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	coord := newOutboxResumeCoordinator(context.Background(), resumeTestEventSink{}, store, disp, hostID, nil, t.Logf)
	mgr, err := engine.NewManager(engine.ManagerConfig{HostID: hostID}, daemonTestExecutor{}, resumeTestEventSink{}, disp, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	handler := buildCommandHandler(mgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))
	ack := &agentv2.JobCompletionAck{
		CompletionId:      rep.GetCompletionId(),
		JobId:             jobID,
		ExecutionEpoch:    1,
		LeaseFencingToken: leaseToken,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
		Detail:            "stale_epoch",
	}
	if coord.InterceptStaleEpochAck(ack) {
		t.Fatalf("ordinary stale_epoch ACK without handoff must not be intercepted")
	}
	out := handler(context.Background(), natsclient.ReceivedCommand{
		Envelope: &agentv2.Envelope{Payload: &agentv2.Envelope_JobCompletionAck{JobCompletionAck: ack}},
	})
	if out.Disposition != natsclient.CommandAck {
		t.Fatalf("disposition = %v, want CommandAck", out.Disposition)
	}
	if store.Len() != 0 {
		t.Fatalf("store.Len = %d, want 0 after ordinary stale_epoch ApplyAck", store.Len())
	}
}

type blockingEnqueueOutbox struct {
	*outbox.Dispatcher
	entered chan struct{}
	release chan struct{}
	once    sync.Once
}

func (o *blockingEnqueueOutbox) EnqueueAndNotify(rep *agentv2.JobCompletionReport) (*agentv2.JobCompletionReport, error) {
	o.once.Do(func() {
		close(o.entered)
		<-o.release
	})
	return o.Dispatcher.EnqueueAndNotify(rep)
}

// R4-C counterexample turned positive: while a naturally completing job is
// blocked inside enqueueTerminalReportWithRetry (e.g. disk fsync) and no
// R_active existed at handoff entry, a concurrent ResumeActiveJob triggered by
// OnReconnect must be rejected by the terminalHandoff gate (0 new R_active, 0
// published requests). The e1 report must then settle as ACCEPTED(e1) rather
// than being deleted by a stale_epoch ACK.
func TestR4CResumeDuringTerminalEnqueueBlockedAndReportSettles(t *testing.T) {
	const (
		hostID     = "host-r4c-e2e"
		jobID      = int64(94801)
		leaseToken = uint64(107)
	)
	store, err := outbox.Open(t.TempDir())
	if err != nil {
		t.Fatalf("outbox.Open: %v", err)
	}
	peer := newUnit2HandoffPeer(true)
	disp, err := outbox.NewDispatcher(store, peer, outbox.DispatcherConfig{
		InitialRetry: 20 * time.Millisecond,
		MaxRetry:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	blocking := &blockingEnqueueOutbox{
		Dispatcher: disp,
		entered:    make(chan struct{}),
		release:    make(chan struct{}),
	}
	var releaseOnce sync.Once
	releaseAll := func() { releaseOnce.Do(func() { close(blocking.release) }) }
	defer releaseAll()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var wg sync.WaitGroup
	coord := newOutboxResumeCoordinator(ctx, peer, store, disp, hostID, &wg, t.Logf)
	coord.maxAttempts = 2
	coord.attemptTimeout = 100 * time.Millisecond
	coord.initialBackoff = 5 * time.Millisecond

	mgr, err := engine.NewManager(engine.ManagerConfig{
		HostID: hostID,
		OnPrepareTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string) {
			coord.RegisterHandoff(rep, activeResumeRequestID)
		},
		OnCancelTerminalResumeHandoff: func(completionID string) {
			coord.ClearHandoff(completionID)
		},
		OnFinalizeTerminalResumeHandoff: func(rep *agentv2.JobCompletionReport, activeResumeRequestID string, promotedEpoch uint64) {
			coord.FinalizeTerminalHandoff(rep, activeResumeRequestID, promotedEpoch)
		},
	}, daemonTestExecutor{}, peer, blocking, nil, store)
	if err != nil {
		t.Fatalf("engine.NewManager: %v", err)
	}
	handler := buildCommandHandler(mgr, store, nil, nil, nil, nil, nil, nil, t.Logf,
		withOutboxResumeCoordinator(coord))
	peer.setHandler(handler)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_ = disp.Run(ctx)
	}()

	if err := mgr.Dispatch(&agentv2.StageDispatchCommand{
		CommandId: "r4c-e2e", PlanRunId: 1, RootPlanRunId: 1, JobId: jobID,
		HostId: hostID, DeviceSerial: "S-R4C-E2E", ExecutionEpoch: 1, LeaseFencingToken: leaseToken,
		SpecialtyKey: "monkey",
		Steps: []*agentv2.StageStepSpec{
			{StepId: "launch", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_launch"},
			{StepId: "disarm", Stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "monkey_teardown"},
		},
	}); err != nil {
		t.Fatalf("Dispatch: %v", err)
	}
	select {
	case <-blocking.entered:
	case <-time.After(2 * time.Second):
		t.Fatalf("job never reached terminal enqueue")
	}

	// Concurrent OnReconnect-like ResumeActiveJob hits the terminal handoff
	// window while activeJobs is still present.
	resumeErrCh := make(chan error, 1)
	go func() {
		_, e := mgr.ResumeActiveJob(ctx, jobID, 1, 100*time.Millisecond, time.Millisecond)
		resumeErrCh <- e
	}()
	var resumeErr error
	select {
	case resumeErr = <-resumeErrCh:
	case <-time.After(2 * time.Second):
		releaseAll()
		t.Fatalf("ResumeActiveJob did not return during terminal enqueue")
	}
	// Always release the blocked enqueue before assertions so cleanup runs even
	// under a mutation that lets ResumeActiveJob through.
	releaseAll()
	mgr.Wait()

	if !errors.Is(resumeErr, engine.ErrJobNotActive) {
		t.Fatalf("ResumeActiveJob during terminal enqueue err = %v, want ErrJobNotActive", resumeErr)
	}
	waitResumeRecoveryCondition(t, 4*time.Second, "e1 report accepted without resume", func() bool {
		return store.Len() == 0
	})
	snap := peer.snapshot()
	if len(snap.requests) != 0 {
		t.Fatalf("JobResumeRequest published during terminal enqueue: %+v", snap.requests)
	}
	if snap.staleAcks != 0 {
		t.Fatalf("stale_epoch ACKs = %d, want 0 (report must settle at e1)", snap.staleAcks)
	}
	if snap.acceptedAcks < 1 || snap.completedEpoch != 1 {
		t.Fatalf("e1 report was not accepted: accepted=%d completedEpoch=%d", snap.acceptedAcks, snap.completedEpoch)
	}
	sawAcceptedE1 := false
	for _, rep := range snap.completionReports {
		if rep.GetJobId() == jobID && rep.GetExecutionEpoch() == 1 {
			sawAcceptedE1 = true
		}
		if rep.GetExecutionEpoch() != 1 {
			t.Fatalf("unexpected completion epoch %d in R4-C settlement", rep.GetExecutionEpoch())
		}
	}
	if !sawAcceptedE1 {
		t.Fatalf("no e1 completion report was replayed/accepted")
	}

	cancel()
	waitGroupWait(t, &wg, 3*time.Second, "R4-C e2e cleanup")
}
