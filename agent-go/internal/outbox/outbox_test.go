package outbox

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/natsclient"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go/jetstream"
	"google.golang.org/protobuf/proto"
)

func sampleCompletion(id string, jobID int64) *agentv2.JobCompletionReport {
	return &agentv2.JobCompletionReport{
		CompletionId:      id,
		PlanRunId:         1001,
		RootPlanRunId:     1000,
		JobId:             jobID,
		HostId:            "host-ob-01",
		DeviceSerial:      "SER01",
		ExecutionEpoch:    2,
		LeaseFencingToken: 42,
		TerminalStatus:    agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED,
		TerminationReason: "completed",
		TeardownStatus:    "clean",
		DisarmResults: []*agentv2.FamilyDisarmResult{
			{
				ObligationFamily: "monkey",
				Result:           agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED,
				ProbeEvidence:    "pid_gone",
			},
		},
		LogStreamFinalSeq:  5,
		LogOccurrenceCount: 5,
		LogStreamComplete:  true,
		HasLaunchReceipt:   true,
	}
}

func TestStoreCrashPersistenceIdempotencyAndAckFencing(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}

	// Reject path-traversal completion_id.
	bad := sampleCompletion("../evil", 5001)
	if _, err := store.Enqueue(bad); !errors.Is(err, ErrInvalidReport) {
		t.Fatalf("expected ErrInvalidReport on traversal completion_id, got %v", err)
	}

	rep := sampleCompletion("comp-5001-e2", 5001)
	saved, err := store.Enqueue(rep)
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	if len(saved.GetTerminalPayloadDigest()) != 64 {
		t.Fatalf("expected 64-char sha256 digest, got %q", saved.GetTerminalPayloadDigest())
	}

	// Re-enqueue identical payload must be idempotent (including uppercase caller digest normalization, N3).
	if _, err := store.Enqueue(rep); err != nil {
		t.Fatalf("idempotent Enqueue failed: %v", err)
	}
	upperCopy := sampleCompletion("comp-5001-e2", 5001)
	upperCopy.TerminalPayloadDigest = strings.ToUpper(saved.GetTerminalPayloadDigest())
	if _, err := store.Enqueue(upperCopy); err != nil {
		t.Fatalf("idempotent Enqueue with uppercase digest failed: %v", err)
	}

	// HasJobEpoch must reject stale epochs <= stored epoch (R3).
	if !store.HasJobEpoch(5001, 1) || !store.HasJobEpoch(5001, 2) || store.HasJobEpoch(5001, 3) {
		t.Fatalf("unexpected HasJobEpoch results for stored epoch=2: e1=%v e2=%v e3=%v",
			store.HasJobEpoch(5001, 1), store.HasJobEpoch(5001, 2), store.HasJobEpoch(5001, 3))
	}

	// Conflicting payload under same completion_id must return ErrPayloadConflict.
	conflict := sampleCompletion("comp-5001-e2", 5001)
	conflict.TerminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED
	if _, err := store.Enqueue(conflict); !errors.Is(err, ErrPayloadConflict) {
		t.Fatalf("expected ErrPayloadConflict, got %v", err)
	}

	// Simulate crash + process restart by opening a brand new Store on the same directory.
	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 1 || reloaded.Pending()[0].GetTerminalPayloadDigest() != saved.GetTerminalPayloadDigest() {
		t.Fatalf("reloaded outbox mismatch: len=%d", reloaded.Len())
	}

	// Non-terminal ACKs (UNSPECIFIED & RETRYABLE_ERROR) must NOT delete disk state.
	for _, nonTerm := range []agentv2.TerminalAckStatus{
		agentv2.TerminalAckStatus_TERMINAL_ACK_UNSPECIFIED,
		agentv2.TerminalAckStatus_TERMINAL_ACK_RETRYABLE_ERROR,
	} {
		if settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
			CompletionId:      "comp-5001-e2",
			JobId:             5001,
			ExecutionEpoch:    2,
			LeaseFencingToken: 42,
			AckStatus:         nonTerm,
		}); settled || !errors.Is(err, ErrNonTerminalAck) {
			t.Fatalf("expected ErrNonTerminalAck for %v, got (%v, %v)", nonTerm, settled, err)
		}
	}
	if reloaded.Len() != 1 {
		t.Fatalf("entry must remain after non-terminal acks")
	}

	// Fencing mismatch must NOT delete disk state.
	if settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
		CompletionId:      "comp-5001-e2",
		JobId:             5001,
		ExecutionEpoch:    1, // stale epoch mismatch
		LeaseFencingToken: 42,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
	}); settled || !errors.Is(err, ErrAckFencingMismatch) {
		t.Fatalf("expected ErrAckFencingMismatch, got (%v, %v)", settled, err)
	}
	if reloaded.Len() != 1 {
		t.Fatalf("entry must remain after fencing mismatch ack")
	}

	// All 4 ADR-0073 D5.2 terminal ACK statuses must settle & delete persisted file.
	for i, status := range []agentv2.TerminalAckStatus{
		agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
		agentv2.TerminalAckStatus_TERMINAL_ACK_IDEMPOTENT_DUPLICATE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
		agentv2.TerminalAckStatus_TERMINAL_ACK_PAYLOAD_CONFLICT,
	} {
		cid := "comp-term-" + string(rune('a'+i))
		if i == 0 {
			cid = "comp-5001-e2"
		} else {
			if _, err := reloaded.Enqueue(sampleCompletion(cid, int64(5001+i))); err != nil {
				t.Fatalf("Enqueue(%s): %v", cid, err)
			}
		}
		settled, err := reloaded.ApplyAck(&agentv2.JobCompletionAck{
			CompletionId:      cid,
			JobId:             int64(5001 + i),
			ExecutionEpoch:    2,
			LeaseFencingToken: 42,
			AckStatus:         status,
		})
		if !settled || err != nil {
			t.Fatalf("ApplyAck(%v) = (%v, %v), want (true, nil)", status, settled, err)
		}
	}
	if reloaded.Len() != 0 {
		t.Fatalf("expected empty outbox after settling all entries, got %d", reloaded.Len())
	}
}

type flakyPublisher struct {
	failFirst int32
	attempts  atomic.Int32
	mu        sync.Mutex
	seen      []*agentv2.JobCompletionReport
}

func (f *flakyPublisher) PublishEventEnvelope(
	_ context.Context,
	_ string,
	_ string,
	env *agentv2.Envelope,
) (*jetstream.PubAck, error) {
	n := f.attempts.Add(1)
	if n <= f.failFirst {
		return nil, errors.New("simulated transient NATS disconnect")
	}
	f.mu.Lock()
	f.seen = append(f.seen, env.GetJobCompletionReport())
	f.mu.Unlock()
	return &jetstream.PubAck{Stream: "STP_EVENTS", Sequence: uint64(n)}, nil
}

func TestDispatcherRetriesUntilTerminalAck(t *testing.T) {
	store, err := Open(t.TempDir())
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	pub := &flakyPublisher{failFirst: 2}
	disp, err := NewDispatcher(store, pub, DispatcherConfig{
		InitialRetry: 15 * time.Millisecond,
		MaxRetry:     40 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- disp.Run(ctx)
	}()

	if _, err := disp.EnqueueAndNotify(sampleCompletion("comp-retry-1", 6001)); err != nil {
		t.Fatalf("EnqueueAndNotify: %v", err)
	}

	// Wait until attempt #3 succeeds.
	deadline := time.Now().Add(3 * time.Second)
	for pub.attempts.Load() < 3 {
		if time.Now().After(deadline) {
			cancel()
			t.Fatalf("timed out waiting for retry delivery, attempts=%d", pub.attempts.Load())
		}
		time.Sleep(10 * time.Millisecond)
	}

	// Settle via terminal ACK and verify outbox clears cleanly.
	settled, err := store.ApplyAck(&agentv2.JobCompletionAck{
		CompletionId:      "comp-retry-1",
		JobId:             6001,
		ExecutionEpoch:    2,
		LeaseFencingToken: 42,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
	})
	if !settled || err != nil {
		cancel()
		t.Fatalf("ApplyAck: (%v, %v)", settled, err)
	}

	cancel()
	if err := <-done; err != nil && !errors.Is(err, context.Canceled) {
		t.Fatalf("Dispatcher.Run exit err = %v", err)
	}
	if store.Len() != 0 {
		t.Fatalf("expected store.Len() == 0")
	}
}

func TestDispatcherRetriesBypassJetStreamDedupAfterRetryableAck(t *testing.T) {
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
		t.Fatalf("embedded NATS failed to start")
	}
	defer func() {
		srv.Shutdown()
		srv.WaitForShutdown()
	}()

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	nc, err := natsclient.Connect(ctx, natsclient.Config{
		URL:    fmt.Sprintf("nats://127.0.0.1:%d", port),
		HostID: "host-r1",
	})
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	defer nc.Close()

	if err := nc.EnsureTopology(ctx, natsclient.TopologyConfig{StreamMaxBytes: 64 * 1024 * 1024}); err != nil {
		t.Fatalf("EnsureTopology: %v", err)
	}

	store, err := Open(t.TempDir())
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	disp, err := NewDispatcher(store, nc, DispatcherConfig{})
	if err != nil {
		t.Fatalf("NewDispatcher: %v", err)
	}
	if _, err := store.Enqueue(sampleCompletion("comp-r1-dedup", 6099)); err != nil {
		t.Fatalf("Enqueue: %v", err)
	}

	evStream, err := nc.JetStream().Stream(ctx, natsclient.StreamEvents)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	cons, err := evStream.CreateOrUpdateConsumer(ctx, jetstream.ConsumerConfig{
		Durable:       "cp_r1_verify",
		AckPolicy:     jetstream.AckExplicitPolicy,
		FilterSubject: natsclient.JobEventSubject(6099, "complete"),
	})
	if err != nil {
		t.Fatalf("CreateOrUpdateConsumer: %v", err)
	}

	// Simulate 3 retries within JetStream's 2-minute duplicate window (e.g. after RETRYABLE_ERROR).
	for attempt := 1; attempt <= 3; attempt++ {
		pubCount, err := disp.FlushOnce(ctx)
		if err != nil || pubCount != 1 {
			t.Fatalf("attempt %d FlushOnce = (%d, %v), want (1, nil)", attempt, pubCount, err)
		}
		msg, err := cons.Next(jetstream.FetchMaxWait(2 * time.Second))
		if err != nil {
			t.Fatalf("attempt %d retry was silently dropped by JetStream dedup window: %v", attempt, err)
		}
		_ = msg.Ack()
		if attempt < 3 {
			// Control plane replies RETRYABLE_ERROR -> disk entry must remain!
			if settled, err := store.ApplyAck(&agentv2.JobCompletionAck{
				CompletionId:      "comp-r1-dedup",
				JobId:             6099,
				ExecutionEpoch:    2,
				LeaseFencingToken: 42,
				AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_RETRYABLE_ERROR,
			}); settled || !errors.Is(err, ErrNonTerminalAck) {
				t.Fatalf("expected ErrNonTerminalAck on attempt %d, got (%v, %v)", attempt, settled, err)
			}
		}
	}

	info, err := evStream.Info(ctx)
	if err != nil {
		t.Fatalf("Stream.Info: %v", err)
	}
	if info.State.Msgs != 3 {
		t.Fatalf("STP_EVENTS stored msgs = %d, want 3 (zero silent dedup swallow)", info.State.Msgs)
	}

	// Final ACCEPTED ACK settles and removes the disk outbox entry.
	if settled, err := store.ApplyAck(&agentv2.JobCompletionAck{
		CompletionId:      "comp-r1-dedup",
		JobId:             6099,
		ExecutionEpoch:    2,
		LeaseFencingToken: 42,
		AckStatus:         agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
	}); !settled || err != nil || store.Len() != 0 {
		t.Fatalf("final ApplyAck failed: settled=%v err=%v len=%d", settled, err, store.Len())
	}
}

func TestAckRequiresResumeHandshakeDetails(t *testing.T) {
	cases := []struct {
		name string
		ack  *agentv2.JobCompletionAck
		want bool
	}{
		{"nil", nil, false},
		{
			"unknown_job_requires_resume_handshake",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "unknown_job_requires_resume_handshake",
			},
			true,
		},
		{
			"lease_expired",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "lease_expired",
			},
			true,
		},
		{
			"lease_expired_trimmed",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "  lease_expired\n",
			},
			true,
		},
		{
			"empty_detail",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "",
			},
			false,
		},
		{
			"job_already_terminal_detail",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "job_already_terminal:FAILED",
			},
			false,
		},
		{
			"accepted_same_detail",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_ACCEPTED,
				Detail:    "unknown_job_requires_resume_handshake",
			},
			false,
		},
		{
			"idempotent_duplicate_same_detail",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_IDEMPOTENT_DUPLICATE,
				Detail:    "lease_expired",
			},
			false,
		},
		{
			"retryable_error",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_RETRYABLE_ERROR,
				Detail:    "unknown_job_requires_resume_handshake",
			},
			false,
		},
		{
			"partial_detail_prefix",
			&agentv2.JobCompletionAck{
				AckStatus: agentv2.TerminalAckStatus_TERMINAL_ACK_STALE_EPOCH_OR_LEASE,
				Detail:    "unknown_job_requires_resume",
			},
			false,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := AckRequiresResumeHandshake(tc.ack); got != tc.want {
				t.Fatalf("AckRequiresResumeHandshake(%+v) = %v, want %v", tc.ack, got, tc.want)
			}
		})
	}
}

func TestStoreGetReturnsDeepCopy(t *testing.T) {
	store, err := Open(t.TempDir())
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	rep := sampleCompletion("comp-7001-e2-l42", 7001)
	saved, err := store.Enqueue(rep)
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}

	got, ok := store.Get("comp-7001-e2-l42")
	if !ok || got == nil {
		t.Fatalf("Get returned ok=%v rep=%v", ok, got)
	}
	if got.GetTerminalPayloadDigest() != saved.GetTerminalPayloadDigest() ||
		got.GetExecutionEpoch() != 2 ||
		got.GetJobId() != 7001 {
		t.Fatalf("unexpected Get result: %+v", got)
	}
	// Mutating the returned clone must not affect the stored entry.
	got.TerminationReason = "mutated"
	got.TerminalStatus = agentv2.JobTerminalStatus_JOB_TERMINAL_FAILED
	again, ok := store.Get("comp-7001-e2-l42")
	if !ok {
		t.Fatalf("Get after mutation failed")
	}
	if again.GetTerminationReason() != "completed" ||
		again.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("Get did not return a deep copy: %+v", again)
	}
	if missing, ok := store.Get("comp-missing"); ok || missing != nil {
		t.Fatalf("Get(missing) = (%v, %v), want (nil, false)", missing, ok)
	}
}

func TestStorePromoteEpochAtomicCrashSafeAndIdempotent(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	oldID := "comp-7101-e1-l42"
	rep := sampleCompletion(oldID, 7101)
	rep.ExecutionEpoch = 1
	saved, err := store.Enqueue(rep)
	if err != nil {
		t.Fatalf("Enqueue: %v", err)
	}
	oldDigest := saved.GetTerminalPayloadDigest()
	oldPath := filepath.Join(dir, oldID+".pb")

	// Missing completion_id is a no-op.
	if got, changed, err := store.PromoteEpoch("comp-missing", 7101, 42, 2); got != nil || changed || err != nil {
		t.Fatalf("PromoteEpoch(missing) = (%v, %v, %v), want (nil, false, nil)", got, changed, err)
	}

	// Fencing mismatch must fail closed and leave disk untouched.
	if got, changed, err := store.PromoteEpoch(oldID, 7102, 42, 2); !errors.Is(err, ErrAckFencingMismatch) || got != nil || changed {
		t.Fatalf("PromoteEpoch(job mismatch) = (%v, %v, %v), want ErrAckFencingMismatch", got, changed, err)
	}
	if got, changed, err := store.PromoteEpoch(oldID, 7101, 43, 2); !errors.Is(err, ErrAckFencingMismatch) || got != nil || changed {
		t.Fatalf("PromoteEpoch(lease mismatch) = (%v, %v, %v), want ErrAckFencingMismatch", got, changed, err)
	}
	if store.Len() != 1 {
		t.Fatalf("fencing mismatch must not change store length, got %d", store.Len())
	}

	// newEpoch <= stored epoch returns a clone without touching disk.
	for _, sameEpoch := range []uint64{1, 0} {
		same, changed, err := store.PromoteEpoch(oldID, 7101, 42, sameEpoch)
		if err != nil || changed {
			t.Fatalf("PromoteEpoch(epoch %d) = (changed=%v, err=%v), want (false, nil)", sameEpoch, changed, err)
		}
		if same.GetCompletionId() != oldID || same.GetExecutionEpoch() != 1 ||
			same.GetTerminalPayloadDigest() != oldDigest {
			t.Fatalf("PromoteEpoch(epoch %d) unexpectedly mutated entry: %+v", sameEpoch, same)
		}
		if _, err := os.Stat(oldPath); err != nil {
			t.Fatalf("PromoteEpoch(epoch %d) removed old file: %v", sameEpoch, err)
		}
	}

	// e1 -> e2 persists new .pb, deletes old .pb, recomputes digest atomically.
	promoted, changed, err := store.PromoteEpoch(oldID, 7101, 42, 2)
	if err != nil {
		t.Fatalf("PromoteEpoch(e2): %v", err)
	}
	if !changed {
		t.Fatalf("PromoteEpoch(e2) changed=false, want true")
	}
	newID := "comp-7101-e2-l42"
	if promoted.GetCompletionId() != newID ||
		promoted.GetExecutionEpoch() != 2 ||
		promoted.GetJobId() != 7101 ||
		promoted.GetLeaseFencingToken() != 42 ||
		promoted.GetTerminalStatus() != agentv2.JobTerminalStatus_JOB_TERMINAL_COMPLETED {
		t.Fatalf("unexpected promoted report: %+v", promoted)
	}
	if len(promoted.GetDisarmResults()) != 1 ||
		promoted.GetDisarmResults()[0].GetObligationFamily() != "monkey" {
		t.Fatalf("promoted report lost disarm results: %+v", promoted.GetDisarmResults())
	}
	wantDigest, err := ComputeTerminalPayloadDigest(promoted)
	if err != nil {
		t.Fatalf("ComputeTerminalPayloadDigest: %v", err)
	}
	if promoted.GetTerminalPayloadDigest() != wantDigest || promoted.GetTerminalPayloadDigest() == oldDigest {
		t.Fatalf("digest not recomputed: got=%q want=%q old=%q",
			promoted.GetTerminalPayloadDigest(), wantDigest, oldDigest)
	}
	if store.Len() != 1 {
		t.Fatalf("store.Len = %d, want 1", store.Len())
	}
	if _, ok := store.Get(oldID); ok {
		t.Fatalf("old completion_id still present after promotion")
	}
	if got, ok := store.Get(newID); !ok || got.GetExecutionEpoch() != 2 || got.GetTerminalPayloadDigest() != wantDigest {
		t.Fatalf("new completion_id missing/wrong after promotion: ok=%v rep=%+v", ok, got)
	}
	if _, err := os.Stat(oldPath); !os.IsNotExist(err) {
		t.Fatalf("old .pb file still exists after promotion: stat err=%v", err)
	}
	newPath := filepath.Join(dir, newID+".pb")
	raw, err := os.ReadFile(newPath)
	if err != nil {
		t.Fatalf("read promoted .pb: %v", err)
	}
	var onDisk agentv2.JobCompletionReport
	if err := proto.Unmarshal(raw, &onDisk); err != nil {
		t.Fatalf("unmarshal promoted .pb: %v", err)
	}
	if onDisk.GetCompletionId() != newID || onDisk.GetExecutionEpoch() != 2 ||
		onDisk.GetTerminalPayloadDigest() != wantDigest {
		t.Fatalf("promoted .pb content mismatch: %+v", &onDisk)
	}

	// Simulated restart reloads the exact e2 entry.
	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 1 {
		t.Fatalf("reloaded.Len = %d, want 1", reloaded.Len())
	}
	entry := reloaded.Pending()[0]
	if entry.GetCompletionId() != newID ||
		entry.GetExecutionEpoch() != 2 ||
		entry.GetTerminalPayloadDigest() != wantDigest ||
		entry.GetJobId() != 7101 ||
		entry.GetLeaseFencingToken() != 42 {
		t.Fatalf("reloaded promoted entry mismatch: %+v", entry)
	}
	// Promoting the same entry to a lower/equal epoch is a no-op after reload.
	lower, changed, err := reloaded.PromoteEpoch(newID, 7101, 42, 1)
	if err != nil || changed || lower.GetCompletionId() != newID || lower.GetExecutionEpoch() != 2 {
		t.Fatalf("PromoteEpoch(equal/lower after reload) = (%+v, %v, %v)", lower, changed, err)
	}
}

func TestStorePromoteEpochHandlesCrashLeftoverHighEpochEntry(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	oldID := "comp-7201-e1-l55"
	oldRep := sampleCompletion(oldID, 7201)
	oldRep.ExecutionEpoch = 1
	oldRep.LeaseFencingToken = 55
	if _, err := store.Enqueue(oldRep); err != nil {
		t.Fatalf("Enqueue(old): %v", err)
	}

	// Simulate a crash that left BOTH the promoted e2 report and the old e1
	// report on disk (reload path loads both entries).
	newID := "comp-7201-e2-l55"
	newRep := sampleCompletion(newID, 7201)
	newRep.ExecutionEpoch = 2
	newRep.LeaseFencingToken = 55
	if _, err := store.Enqueue(newRep); err != nil {
		t.Fatalf("Enqueue(new): %v", err)
	}
	if store.Len() != 2 {
		t.Fatalf("precondition store.Len = %d, want 2", store.Len())
	}

	promoted, changed, err := store.PromoteEpoch(oldID, 7201, 55, 2)
	if err != nil {
		t.Fatalf("PromoteEpoch with crash leftover: %v", err)
	}
	if !changed || promoted.GetCompletionId() != newID || promoted.GetExecutionEpoch() != 2 {
		t.Fatalf("unexpected promote result with leftover: changed=%v rep=%+v", changed, promoted)
	}
	if store.Len() != 1 {
		t.Fatalf("store.Len = %d, want 1 after deleting superseded old entry", store.Len())
	}
	if _, ok := store.Get(oldID); ok {
		t.Fatalf("old entry still present after crash-leftover promote")
	}
	pbFiles, err := filepath.Glob(filepath.Join(dir, "*.pb"))
	if err != nil {
		t.Fatalf("Glob: %v", err)
	}
	if len(pbFiles) != 1 || filepath.Base(pbFiles[0]) != newID+".pb" {
		t.Fatalf("disk .pb files = %v, want only %s.pb", pbFiles, newID)
	}
}

// R3: a crash between PromoteEpoch's "write promoted .pb + sync" and
// "remove superseded .pb" leaves both files on disk. Open(dir) must deduplicate
// immediately on startup (highest execution_epoch wins) so Pending() never
// replays the superseded low-epoch report.
func TestStoreOpenDeduplicatesCrashLeftoverHighEpoch(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	oldID := "comp-94776-e1-l42"
	rep := sampleCompletion(oldID, 94776)
	rep.ExecutionEpoch = 1
	if _, err := store.Enqueue(rep); err != nil {
		t.Fatalf("Enqueue(old): %v", err)
	}
	oldPath := filepath.Join(dir, oldID+".pb")
	oldBytes, err := os.ReadFile(oldPath)
	if err != nil {
		t.Fatalf("ReadFile(old): %v", err)
	}
	newID := "comp-94776-e2-l42"
	if _, changed, err := store.PromoteEpoch(oldID, 94776, 42, 2); err != nil || !changed {
		t.Fatalf("PromoteEpoch: changed=%v err=%v", changed, err)
	}
	// Simulate crash before old deletion: restore only the durable old .pb file.
	if err := os.WriteFile(oldPath, oldBytes, 0o600); err != nil {
		t.Fatalf("restore old .pb: %v", err)
	}
	if err := syncDir(dir); err != nil {
		t.Fatalf("syncDir: %v", err)
	}
	crashFiles, err := filepath.Glob(filepath.Join(dir, "*.pb"))
	if err != nil {
		t.Fatalf("Glob(crash): %v", err)
	}
	if len(crashFiles) != 2 {
		t.Fatalf("precondition: crash disk image has %d .pb files, want 2", len(crashFiles))
	}

	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 1 {
		t.Fatalf("reloaded.Len = %d, want 1", reloaded.Len())
	}
	pending := reloaded.Pending()
	if len(pending) != 1 ||
		pending[0].GetCompletionId() != newID ||
		pending[0].GetExecutionEpoch() != 2 ||
		pending[0].GetJobId() != 94776 ||
		pending[0].GetLeaseFencingToken() != 42 {
		t.Fatalf("Pending after crash reload = %+v, want only promoted %s e2", pending, newID)
	}
	if _, ok := reloaded.Get(oldID); ok {
		t.Fatalf("superseded %s still present after Open dedupe", oldID)
	}
	files, err := filepath.Glob(filepath.Join(dir, "*.pb"))
	if err != nil {
		t.Fatalf("Glob(reloaded): %v", err)
	}
	if len(files) != 1 || filepath.Base(files[0]) != newID+".pb" {
		t.Fatalf("disk .pb after Open dedupe = %v, want only %s.pb", files, newID)
	}
}

func TestStoreOpenDedupePreservesDifferentJobsAndLeaseTokens(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	oldID := "comp-94801-e1-l42"
	oldRep := sampleCompletion(oldID, 94801)
	oldRep.ExecutionEpoch = 1
	if _, err := store.Enqueue(oldRep); err != nil {
		t.Fatalf("Enqueue(old): %v", err)
	}
	oldBytes, err := os.ReadFile(filepath.Join(dir, oldID+".pb"))
	if err != nil {
		t.Fatalf("ReadFile(old): %v", err)
	}
	if _, _, err := store.PromoteEpoch(oldID, 94801, 42, 2); err != nil {
		t.Fatalf("PromoteEpoch: %v", err)
	}
	// Restore superseded old file.
	if err := os.WriteFile(filepath.Join(dir, oldID+".pb"), oldBytes, 0o600); err != nil {
		t.Fatalf("restore old: %v", err)
	}
	// Other job (same lease token) and same job with a different lease token must
	// not be deduped away by the crash-leftover pass.
	otherJob := sampleCompletion("comp-94802-e1-l42", 94802)
	otherJob.ExecutionEpoch = 1
	if _, err := store.Enqueue(otherJob); err != nil {
		t.Fatalf("Enqueue(otherJob): %v", err)
	}
	otherLease := sampleCompletion("comp-94801-e1-l43", 94801)
	otherLease.ExecutionEpoch = 1
	otherLease.LeaseFencingToken = 43
	if _, err := store.Enqueue(otherLease); err != nil {
		t.Fatalf("Enqueue(otherLease): %v", err)
	}
	if err := syncDir(dir); err != nil {
		t.Fatalf("syncDir: %v", err)
	}

	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 3 {
		t.Fatalf("reloaded.Len = %d, want 3 (e2 promoted + other job + other lease token)", reloaded.Len())
	}
	if _, ok := reloaded.Get(oldID); ok {
		t.Fatalf("superseded %s still present after Open dedupe", oldID)
	}
	for _, wantID := range []string{"comp-94801-e2-l42", "comp-94802-e1-l42", "comp-94801-e1-l43"} {
		if _, ok := reloaded.Get(wantID); !ok {
			t.Fatalf("Open dedupe dropped unrelated entry %s", wantID)
		}
	}
}

// R4-A: PromoteByJobFence atomically promotes the matching (job_id, lease_token)
// lower-epoch outbox report after a late granted JobResumeResponse.
func TestStorePromoteByJobFence(t *testing.T) {
	dir := t.TempDir()
	store, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	targetID := "comp-95001-e1-l91"
	target := sampleCompletion(targetID, 95001)
	target.ExecutionEpoch = 1
	target.LeaseFencingToken = 91
	savedTarget, err := store.Enqueue(target)
	if err != nil {
		t.Fatalf("Enqueue(target): %v", err)
	}
	oldDigest := savedTarget.GetTerminalPayloadDigest()

	otherJob := sampleCompletion("comp-95002-e1-l91", 95002)
	otherJob.ExecutionEpoch = 1
	otherJob.LeaseFencingToken = 91
	if _, err := store.Enqueue(otherJob); err != nil {
		t.Fatalf("Enqueue(otherJob): %v", err)
	}
	otherToken := sampleCompletion("comp-95001-e1-l92", 95001)
	otherToken.ExecutionEpoch = 1
	otherToken.LeaseFencingToken = 92
	if _, err := store.Enqueue(otherToken); err != nil {
		t.Fatalf("Enqueue(otherToken): %v", err)
	}
	if store.Len() != 3 {
		t.Fatalf("precondition Len = %d, want 3", store.Len())
	}

	// No matching lower-epoch entries -> no-op.
	if oldID, promoted, changed, err := store.PromoteByJobFence(99999, 91, 2); oldID != "" || promoted != nil || changed || err != nil {
		t.Fatalf("PromoteByJobFence(no job) = (%q, %v, %v, %v)", oldID, promoted, changed, err)
	}
	if oldID, promoted, changed, err := store.PromoteByJobFence(95001, 999, 2); oldID != "" || promoted != nil || changed || err != nil {
		t.Fatalf("PromoteByJobFence(no token) = (%q, %v, %v, %v)", oldID, promoted, changed, err)
	}
	if oldID, promoted, changed, err := store.PromoteByJobFence(95001, 91, 1); oldID != "" || promoted != nil || changed || err != nil {
		t.Fatalf("PromoteByJobFence(not lower epoch) = (%q, %v, %v, %v)", oldID, promoted, changed, err)
	}

	oldID, promoted, changed, err := store.PromoteByJobFence(95001, 91, 2)
	if err != nil {
		t.Fatalf("PromoteByJobFence: %v", err)
	}
	if !changed || oldID != targetID || promoted == nil {
		t.Fatalf("PromoteByJobFence = (old=%q promoted=%v changed=%v), want promoted %s", oldID, promoted, changed, targetID)
	}
	newID := "comp-95001-e2-l91"
	if promoted.GetCompletionId() != newID ||
		promoted.GetExecutionEpoch() != 2 ||
		promoted.GetJobId() != 95001 ||
		promoted.GetLeaseFencingToken() != 91 {
		t.Fatalf("unexpected promoted report: %+v", promoted)
	}
	wantDigest, err := ComputeTerminalPayloadDigest(promoted)
	if err != nil {
		t.Fatalf("ComputeTerminalPayloadDigest: %v", err)
	}
	if promoted.GetTerminalPayloadDigest() != wantDigest || promoted.GetTerminalPayloadDigest() == oldDigest {
		t.Fatalf("digest not recomputed: got=%q want=%q old=%q",
			promoted.GetTerminalPayloadDigest(), wantDigest, oldDigest)
	}
	if store.Len() != 3 {
		t.Fatalf("Len after promote = %d, want 3", store.Len())
	}
	if _, ok := store.Get(targetID); ok {
		t.Fatalf("old completion_id still present after PromoteByJobFence")
	}
	if _, ok := store.Get(newID); !ok {
		t.Fatalf("promoted completion_id missing after PromoteByJobFence")
	}
	for _, untouched := range []string{"comp-95002-e1-l91", "comp-95001-e1-l92"} {
		if _, ok := store.Get(untouched); !ok {
			t.Fatalf("unrelated entry %s removed by PromoteByJobFence", untouched)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, targetID+".pb")); !os.IsNotExist(err) {
		t.Fatalf("old target .pb still present: %v", err)
	}
	if _, err := os.Stat(filepath.Join(dir, newID+".pb")); err != nil {
		t.Fatalf("promoted target .pb missing: %v", err)
	}

	reloaded, err := Open(dir)
	if err != nil {
		t.Fatalf("Open(reloaded): %v", err)
	}
	if reloaded.Len() != 3 {
		t.Fatalf("reloaded.Len = %d, want 3", reloaded.Len())
	}
	got, ok := reloaded.Get(newID)
	if !ok || got.GetExecutionEpoch() != 2 || got.GetTerminalPayloadDigest() != wantDigest {
		t.Fatalf("reloaded promoted entry mismatch: ok=%v rep=%+v", ok, got)
	}
}
